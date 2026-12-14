"""All models. Importing this package registers every table on Base.metadata."""

from haltwatch_server.db.models.agents import (
    Agent,
    Budget,
    BudgetLease,
    BudgetLeaseItem,
    BudgetUsage,
    RunBudgetUsage,
    ToolRule,
)
from haltwatch_server.db.models.base import Base
from haltwatch_server.db.models.control import ApprovalRequest, Command, Incident, IncidentEvent
from haltwatch_server.db.models.notify import (
    ActionToken,
    AlertPreference,
    ChannelLinkCode,
    ChannelStatus,
    Job,
    Notification,
    NotificationChannel,
)
from haltwatch_server.db.models.reference import AuditLog, FxRate, ModelPrice
from haltwatch_server.db.models.telemetry import Heartbeat, Run, Span, SpanContent
from haltwatch_server.db.models.tenancy import (
    ApiKey,
    Organization,
    User,
    UserSession,
    Workspace,
    WorkspaceMember,
)

__all__ = [
    "ActionToken",
    "Agent",
    "AlertPreference",
    "ApiKey",
    "ApprovalRequest",
    "AuditLog",
    "Base",
    "Budget",
    "BudgetLease",
    "BudgetLeaseItem",
    "BudgetUsage",
    "ChannelLinkCode",
    "ChannelStatus",
    "Command",
    "FxRate",
    "Heartbeat",
    "Incident",
    "IncidentEvent",
    "Job",
    "ModelPrice",
    "Notification",
    "NotificationChannel",
    "Organization",
    "Run",
    "RunBudgetUsage",
    "Span",
    "SpanContent",
    "ToolRule",
    "User",
    "UserSession",
    "Workspace",
    "WorkspaceMember",
]
