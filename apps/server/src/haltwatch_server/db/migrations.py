"""Helpers shared by Alembic's env.py, the readiness check and the tests."""

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.script import ScriptDirectory

# apps/server  (this file is apps/server/src/haltwatch_server/db/migrations.py)
SERVER_DIR = Path(__file__).resolve().parents[3]

# Daily partitions are created by the migration and the worker, never by the models,
# so schema comparisons must ignore them.
DAY_PARTITION = re.compile(r"^(spans|span_contents|heartbeats)_p\d{8}$")


def alembic_config(database_url: str | None = None) -> Config:
    config = Config(str(SERVER_DIR / "alembic.ini"))
    if database_url:
        config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    return config


@lru_cache
def head_revision() -> str | None:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def include_object(
    obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any
) -> bool:
    return not (type_ == "table" and name is not None and DAY_PARTITION.match(name))
