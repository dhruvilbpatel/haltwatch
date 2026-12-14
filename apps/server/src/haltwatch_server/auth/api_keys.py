"""Agent API keys: hwk_<8-char prefix>_<40-char secret>, stored as SHA-256."""

import hashlib
import hmac
import re
import secrets
import string
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import ApiKey, Workspace

KEY_PATTERN = re.compile(r"hwk_([a-z0-9]{8})_([A-Za-z0-9]{40})")
PREFIX_ALPHABET = string.ascii_lowercase + string.digits
SECRET_ALPHABET = string.ascii_letters + string.digits
LAST_USED_UPDATE_INTERVAL = timedelta(minutes=1)


@dataclass(frozen=True)
class NewApiKey:
    full_key: str
    prefix: str
    key_hash: bytes


@dataclass(frozen=True)
class ApiKeyContext:
    api_key: ApiKey
    workspace: Workspace


def hash_api_key(full_key: str) -> bytes:
    # Keys are long random strings, so a fast hash is safe and keeps every request cheap.
    return hashlib.sha256(full_key.encode()).digest()


def generate_api_key() -> NewApiKey:
    prefix = "".join(secrets.choice(PREFIX_ALPHABET) for _ in range(8))
    secret = "".join(secrets.choice(SECRET_ALPHABET) for _ in range(40))
    full_key = f"hwk_{prefix}_{secret}"
    return NewApiKey(full_key=full_key, prefix=prefix, key_hash=hash_api_key(full_key))


async def authenticate_api_key(
    db: AsyncSession, raw: str, *, now: datetime
) -> ApiKeyContext | None:
    match = KEY_PATTERN.fullmatch(raw)
    if match is None:
        return None
    row = (
        await db.execute(
            select(ApiKey, Workspace)
            .join(Workspace, Workspace.id == ApiKey.workspace_id)
            .where(ApiKey.prefix == match.group(1))
        )
    ).first()
    if row is None:
        return None
    api_key, workspace = row
    if not hmac.compare_digest(api_key.key_hash, hash_api_key(raw)):
        return None
    if api_key.revoked_at is not None or workspace.archived_at is not None:
        return None
    if api_key.last_used_at is None or now - api_key.last_used_at >= LAST_USED_UPDATE_INTERVAL:
        api_key.last_used_at = now
    return ApiKeyContext(api_key=api_key, workspace=workspace)
