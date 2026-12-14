from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from haltwatch_server.db.models import Base

EXPECTED_TABLES = {
    "organizations",
    "users",
    "sessions",
    "workspaces",
    "workspace_members",
    "api_keys",
    "agents",
    "budgets",
    "budget_usage",
    "run_budget_usage",
    "budget_leases",
    "budget_lease_items",
    "tool_rules",
    "runs",
    "spans",
    "span_contents",
    "heartbeats",
    "incidents",
    "incident_events",
    "commands",
    "approval_requests",
    "notification_channels",
    "notifications",
    "jobs",
    "model_prices",
    "fx_rates",
    "audit_log",
    "channel_link_codes",
    "alert_preferences",
    "action_tokens",
    "channel_status",
}

PARTITION_KEYS = {
    "spans": "start_time",
    "span_contents": "span_start_time",
    "heartbeats": "received_at",
}


def test_all_31_tables_are_registered() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES
    assert len(EXPECTED_TABLES) == 31


def test_partitioned_tables_partition_by_day_column() -> None:
    for name, column in PARTITION_KEYS.items():
        table = Base.metadata.tables[name]
        assert table.dialect_options["postgresql"]["partition_by"] == f"RANGE ({column})"
        assert column in table.primary_key.columns


def test_uuid_ids_default_to_uuidv7() -> None:
    for table in Base.metadata.tables.values():
        if "id" in table.c:
            default = table.c.id.server_default
            assert default is not None, table.name
            assert "uuidv7()" in str(default.arg), table.name  # type: ignore[attr-defined]


def test_every_table_compiles_for_postgres() -> None:
    dialect = postgresql.dialect()
    for table in Base.metadata.sorted_tables:
        str(CreateTable(table).compile(dialect=dialect))
        for index in table.indexes:
            str(CreateIndex(index).compile(dialect=dialect))


def test_constraint_names_fit_postgres_limit() -> None:
    for table in Base.metadata.tables.values():
        names = [c.name for c in table.constraints] + [i.name for i in table.indexes]
        for name in names:
            assert name is not None and len(str(name)) <= 63, (table.name, name)
