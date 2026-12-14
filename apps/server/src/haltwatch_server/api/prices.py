"""Model prices: the effective list, and per-workspace overrides set by owners."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import aliased

from haltwatch_server.api.deps import DbSession, client_ip, get_app_settings
from haltwatch_server.api.pagination import (
    DEFAULT_LIMIT,
    Limit,
    decode_cursor,
    encode_cursor,
    parse_uuid,
)
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job, ModelPrice
from haltwatch_server.db.scoped import WorkspaceAccess, get_workspace_for_user, select_model_prices
from haltwatch_server.errors import NotFoundError, ServiceUnavailableError
from haltwatch_server.pricing.lookup import PriceCache, normalize_model
from haltwatch_server.worker.jobs.prices import (
    FETCHED_AT_KEY,
    PRICES_JOB_KIND,
    REFRESH_INTERVAL,
    PriceFetchError,
    http_fetcher,
    refresh_prices,
)

router = APIRouter(prefix="/api/workspaces/{workspace_id}/model-prices", tags=["prices"])

MtokPrice = Annotated[Decimal, Field(ge=0, le=1_000_000, decimal_places=8)]


class PriceOut(BaseModel):
    id: uuid.UUID
    provider: str
    model: str
    input_per_mtok_usd: Decimal
    output_per_mtok_usd: Decimal
    cached_input_per_mtok_usd: Decimal | None
    cache_write_input_per_mtok_usd: Decimal | None
    source: str
    scope: Literal["global", "workspace"]
    valid_from: datetime


class PricePage(BaseModel):
    items: list[PriceOut]
    next_cursor: str | None


class PriceStatus(BaseModel):
    last_refreshed_at: datetime | None
    refresh_every_hours: int


class RefreshResult(PriceStatus):
    changed: int


class PriceOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: Annotated[
        str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=100)
    ]
    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    input_per_mtok_usd: MtokPrice
    output_per_mtok_usd: MtokPrice
    cached_input_per_mtok_usd: MtokPrice | None = None
    cache_write_input_per_mtok_usd: MtokPrice | None = None


def _price_out(price: ModelPrice) -> PriceOut:
    return PriceOut(
        id=price.id,
        provider=price.provider,
        model=price.model,
        input_per_mtok_usd=price.input_per_mtok_usd,
        output_per_mtok_usd=price.output_per_mtok_usd,
        cached_input_per_mtok_usd=price.cached_input_per_mtok_usd,
        cache_write_input_per_mtok_usd=price.cache_write_input_per_mtok_usd,
        source=price.source,
        scope="global" if price.workspace_id is None else "workspace",
        valid_from=price.valid_from,
    )


def _invalidate(request: Request) -> None:
    cast(PriceCache, request.app.state.price_cache).invalidate()


async def _audit(
    db: DbSession,
    access: WorkspaceAccess,
    request: Request,
    current: AuthUser,
    action: str,
    price: ModelPrice,
) -> None:
    await record(
        db,
        action=action,
        actor_type="user",
        actor_id=current.user.id,
        organization_id=access.workspace.organization_id,
        workspace_id=access.workspace.id,
        target_type="model_price",
        target_id=str(price.id),
        ip=client_ip(request),
        details={
            "provider": price.provider,
            "model": price.model,
            "input_per_mtok_usd": str(price.input_per_mtok_usd),
            "output_per_mtok_usd": str(price.output_per_mtok_usd),
        },
    )


@router.get("")
async def list_prices(
    workspace_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
    model: str | None = None,
    cursor: str | None = None,
    limit: Limit = DEFAULT_LIMIT,
) -> PricePage:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    latest = (
        select_model_prices(access)
        .where(ModelPrice.valid_from <= utcnow())
        .ext(distinct_on(ModelPrice.provider, ModelPrice.model, ModelPrice.workspace_id))
        .order_by(
            ModelPrice.provider,
            ModelPrice.model,
            ModelPrice.workspace_id,
            ModelPrice.valid_from.desc(),
        )
        .subquery()
    )
    effective = aliased(ModelPrice, latest)
    stmt = (
        select(effective)
        .order_by(effective.model, effective.provider, effective.id)
        .limit(limit + 1)
    )
    for word in (model or "").split():
        # Search as you type: every word must appear somewhere in the model name or the provider.
        # `OpenAI/gpt-4o` still finds `gpt-4o`, as it did when the search matched from the start.
        typed = word.lower()
        stmt = stmt.where(
            or_(
                effective.model.icontains(typed, autoescape=True),
                effective.model.icontains(normalize_model(word), autoescape=True),
                effective.provider.icontains(typed, autoescape=True),
            )
        )
    if cursor:
        last_model, last_provider, id_text = decode_cursor(cursor, 3)
        last_id = parse_uuid(id_text)
        stmt = stmt.where(
            or_(
                effective.model > last_model,
                and_(effective.model == last_model, effective.provider > last_provider),
                and_(
                    effective.model == last_model,
                    effective.provider == last_provider,
                    effective.id > last_id,
                ),
            )
        )
    prices = list(await db.scalars(stmt))
    next_cursor = None
    if len(prices) > limit:
        last = prices[limit - 1]
        next_cursor = encode_cursor(last.model, last.provider, str(last.id))
    return PricePage(items=[_price_out(p) for p in prices[:limit]], next_cursor=next_cursor)


async def _last_refreshed_at(db: DbSession) -> datetime | None:
    payload = await db.scalar(select(Job.payload).where(Job.kind == PRICES_JOB_KIND))
    stamp = (payload or {}).get(FETCHED_AT_KEY)
    return datetime.fromisoformat(stamp) if isinstance(stamp, str) else None


REFRESH_HOURS = int(REFRESH_INTERVAL.total_seconds() // 3600)


@router.get("/status")
async def price_status(workspace_id: uuid.UUID, current: AuthUser, db: DbSession) -> PriceStatus:
    await get_workspace_for_user(db, current.user, workspace_id)
    return PriceStatus(
        last_refreshed_at=await _last_refreshed_at(db), refresh_every_hours=REFRESH_HOURS
    )


@router.post("/refresh")
async def refresh(
    workspace_id: uuid.UUID, current: AuthUser, request: Request, db: DbSession
) -> RefreshResult:
    """Fetch the global price list now, the same fetch the worker runs every few hours."""
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    now = utcnow()
    state: dict[str, Any] = dict(
        await db.scalar(select(Job.payload).where(Job.kind == PRICES_JOB_KIND)) or {}
    )
    fetch = getattr(request.app.state, "prices_fetch", None) or http_fetcher(
        get_app_settings(request).prices_url
    )
    try:
        changed = await refresh_prices(db, fetch, now=now, state=state, strict=True)
    except PriceFetchError as exc:
        await db.rollback()
        raise ServiceUnavailableError(str(exc)) from exc
    await db.execute(update(Job).where(Job.kind == PRICES_JOB_KIND).values(payload=state))
    await record(
        db,
        action="price.refreshed",
        actor_type="user",
        actor_id=current.user.id,
        organization_id=access.workspace.organization_id,
        workspace_id=access.workspace.id,
        target_type="model_price",
        target_id=None,
        ip=client_ip(request),
        details={"changed": changed},
    )
    await db.commit()
    _invalidate(request)
    return RefreshResult(changed=changed, last_refreshed_at=now, refresh_every_hours=REFRESH_HOURS)


@router.put("/overrides")
async def set_override(
    workspace_id: uuid.UUID,
    body: PriceOverride,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> PriceOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    price = ModelPrice(
        provider=body.provider,
        model=normalize_model(body.model),
        input_per_mtok_usd=body.input_per_mtok_usd,
        output_per_mtok_usd=body.output_per_mtok_usd,
        cached_input_per_mtok_usd=body.cached_input_per_mtok_usd,
        cache_write_input_per_mtok_usd=body.cache_write_input_per_mtok_usd,
        source="manual",
        workspace_id=access.workspace.id,
        valid_from=utcnow(),
    )
    db.add(price)
    await db.flush()
    await _audit(db, access, request, current, "price.override_set", price)
    await db.commit()
    _invalidate(request)
    return _price_out(price)


@router.delete("/overrides/{price_id}", status_code=204)
async def delete_override(
    workspace_id: uuid.UUID,
    price_id: uuid.UUID,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> None:
    """Remove the workspace's override for this provider and model, history included,
    so the global price applies again."""
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    price = await db.scalar(
        select(ModelPrice).where(
            ModelPrice.id == price_id, ModelPrice.workspace_id == access.workspace.id
        )
    )
    if price is None:
        raise NotFoundError("Price override not found")
    await _audit(db, access, request, current, "price.override_deleted", price)
    await db.execute(
        delete(ModelPrice).where(
            ModelPrice.workspace_id == access.workspace.id,
            ModelPrice.provider == price.provider,
            ModelPrice.model == price.model,
        )
    )
    await db.commit()
    _invalidate(request)
