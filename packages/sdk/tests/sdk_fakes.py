"""A stand-in for the Haltwatch API that SDK tests drive: registration, control state,
leases, releases, runs and traces."""

import json
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from haltwatch.transport import Reply

PRICES = {
    "gpt-4o": {
        "input_per_mtok_usd": "2.5",
        "output_per_mtok_usd": "10",
        "cached_input_per_mtok_usd": "1.25",
    },
    # The sample agents' models, at the bundled LiteLLM prices.
    "gpt-4o-mini": {
        "input_per_mtok_usd": "0.15",
        "output_per_mtok_usd": "0.6",
        "cached_input_per_mtok_usd": "0.075",
    },
    "gemini-2.5-flash": {
        "input_per_mtok_usd": "0.3",
        "output_per_mtok_usd": "2.5",
        "cached_input_per_mtok_usd": "0.03",
    },
    "claude-haiku-5-5": {
        "input_per_mtok_usd": "0.1",
        "output_per_mtok_usd": "0.5",
        "cached_input_per_mtok_usd": "0.01",
        "cache_write_input_per_mtok_usd": "0.125",
    },
}


def ok(data: dict[str, Any]) -> Reply:
    return Reply(200, {}, json.dumps(data).encode())


class FakeServer:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.status = "active"
        self.cause: str | None = None
        self.reason: str | None = None
        self.failure_mode = "fail_open"
        self.latest_command_id: str | None = None
        self.lease_amount_usd: str | None = "0.01"
        self.lease_remaining_usd: str | None = None  # sent as `remaining_usd` on an allow
        self.deny: dict[str, Any] | None = None
        # Deny a lease once the spend reported on renewals and releases exceeds this (USD).
        self.deny_after_usd: str | None = None
        self.reported_usd = Decimal(0)
        self.down = False
        self.unauthorized = False
        self.busy: int | None = None  # answer every request with this status (429 or 503)
        self.retry_after: str | None = None  # the Retry-After header sent with `busy`
        self.leases = 0
        self.rules_version = 0
        self.rules: list[dict[str, Any]] = []
        # The reply to POST /v1/control/approvals (None: a pending request "req-1").
        self.approval_create: dict[str, Any] | None = None
        # Replies to successive status polls; the last one repeats.
        self.approval_states: list[dict[str, Any]] = []
        self.approvals_down = False  # approval endpoints raise ConnectionError
        self.approval_busy: int | None = None  # approval endpoints answer this status

    def set(self, **changes: Any) -> None:
        with self.lock:
            for key, value in changes.items():
                setattr(self, key, value)

    def control(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "cause": self.cause,
            "reason": self.reason,
            "failure_mode": self.failure_mode,
            "latest_command_id": self.latest_command_id,
            "poll_s": 5,
            "rules_version": self.rules_version,
        }

    def over_budget(self) -> bool:
        return self.deny_after_usd is not None and self.reported_usd > Decimal(self.deny_after_usd)

    def budget_deny(self) -> dict[str, Any]:
        return {
            "verdict": "deny",
            "currency": "USD",
            "control": self.control(),
            "reason": "budget_exceeded",
            "budget": {
                "period": "run",
                "limit": self.deny_after_usd,
                "spent": str(self.reported_usd),
                "currency": "USD",
            },
        }

    def approval(self, status: str, **changes: Any) -> dict[str, Any]:
        return {
            "id": "req-1",
            "status": status,
            "tool_name": "send_email",
            "expires_in_s": 600,
            "reason": None,
            "decided_by": None,
            "decided_via": None,
            "rules_version": self.rules_version,
            **changes,
        }

    def post(self, path: str, body: bytes, content_type: str = "application/json") -> Reply:
        payload = json.loads(body)
        with self.lock:
            self.requests.append((path, payload))
            if self.down:
                raise ConnectionError("Haltwatch is down")
            if self.unauthorized:
                return Reply(401, {}, b"{}")
            if self.busy is not None:
                headers = {"Retry-After": self.retry_after} if self.retry_after else {}
                return Reply(self.busy, headers, b"{}")
            if path == "/v1/agents":
                return ok({"agent_id": "agent-1", "name": payload["name"], "workspace_id": "w"})
            if path == "/v1/control":
                return ok(self.control())
            if path in ("/v1/control/lease", "/v1/control/release"):
                self.reported_usd += Decimal(payload.get("reported_consumed_usd") or 0)
            if path == "/v1/control/lease":
                if self.deny is None and self.over_budget():
                    return ok(self.budget_deny())
                if self.deny is not None:
                    return ok(
                        {"verdict": "deny", "currency": "INR", "control": self.control()}
                        | self.deny
                    )
                self.leases += 1
                expires = datetime.now(UTC) + timedelta(minutes=5)
                return ok(
                    {
                        "verdict": "allow",
                        "lease_id": f"lease-{self.leases}",
                        "amount": "0.8871" if self.lease_amount_usd else None,
                        "currency": "INR",
                        "amount_usd": self.lease_amount_usd,
                        "remaining_usd": self.lease_remaining_usd,
                        "expires_at": expires.isoformat(),
                        "prices": {m: p for m, p in PRICES.items() if m in payload["models"]},
                        "control": self.control(),
                    }
                )
            if path == "/v1/control/release":
                return ok({"released": True})
            if path == "/v1/control/rules":
                return ok({"version": self.rules_version, "rules": self.rules})
            if path.startswith("/v1/control/approvals"):
                if self.approvals_down:
                    raise ConnectionError("approvals are down")
                if self.approval_busy is not None:
                    return Reply(self.approval_busy, {"Retry-After": "0"}, b"{}")
                if path == "/v1/control/approvals":
                    return ok(self.approval_create or self.approval("pending"))
                state = (
                    self.approval_states.pop(0)
                    if len(self.approval_states) > 1
                    else (
                        self.approval_states[0]
                        if self.approval_states
                        else self.approval("pending")
                    )
                )
                return ok(state)
            return ok({})

    def close(self) -> None:
        return None

    def paths(self) -> list[str]:
        with self.lock:
            return [path for path, _ in self.requests]

    def bodies(self, path: str) -> list[dict[str, Any]]:
        with self.lock:
            return [payload for p, payload in self.requests if p == path]

    def spans(self) -> list[dict[str, Any]]:
        """Every span sent in /v1/traces: name, attributes (flattened; integers stay strings, as
        OTLP sends them), IDs and status code."""
        out: list[dict[str, Any]] = []
        for payload in self.bodies("/v1/traces"):
            for resource in payload["resourceSpans"]:
                for scope in resource["scopeSpans"]:
                    for span in scope["spans"]:
                        attributes = {
                            a["key"]: next(iter(a["value"].values())) for a in span["attributes"]
                        }
                        out.append(
                            {
                                "name": span["name"],
                                "attributes": attributes,
                                "trace_id": span["traceId"],
                                "span_id": span["spanId"],
                                "parent_span_id": span.get("parentSpanId"),
                                "status": span["status"]["code"],
                            }
                        )
        return out
