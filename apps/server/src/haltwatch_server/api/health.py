"""Liveness and readiness checks used by Docker and load balancers."""

from fastapi import APIRouter
from sqlalchemy import text

from haltwatch_server.api.deps import DbSession
from haltwatch_server.db.migrations import head_revision
from haltwatch_server.errors import NotReadyError

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(db: DbSession) -> dict[str, str]:
    try:
        result = await db.execute(text("SELECT version_num FROM alembic_version"))
        current = result.scalar_one_or_none()
    except Exception as exc:
        raise NotReadyError("Database unreachable") from exc
    if current is None or current != head_revision():
        raise NotReadyError("Database schema is not on the newest migration")
    return {"status": "ready", "revision": current}
