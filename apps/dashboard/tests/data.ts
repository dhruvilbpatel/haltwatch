import type {
  Agent,
  Approval,
  AlertPreference,
  BotStatus,
  Channel,
  Budget,
  Command,
  Fx,
  Incident,
  ApiKey,
  Me,
  OrgUser,
  Page,
  Price,
  Run,
  ToolRule,
  Span,
  User,
  Workspace,
} from "@/api/types";

export const WS = "0190a000-0000-7000-8000-000000000001";
export const WS2 = "0190a000-0000-7000-8000-000000000002";
export const NOW = "2026-10-09T12:00:00Z";

let counter = 100;
export function nextId(): string {
  counter += 1;
  return `0190a000-0000-7000-8000-${counter.toString(16).padStart(12, "0")}`;
}

export function nextSpanId(): string {
  counter += 1;
  return counter.toString(16).padStart(16, "0");
}

export function makeUser(overrides: Partial<User> = {}): User {
  return {
    id: "0190a000-0000-7000-8000-0000000000aa",
    organization_id: "0190a000-0000-7000-8000-0000000000bb",
    email: "owner@example.com",
    role: "owner",
    must_change_password: false,
    ...overrides,
  };
}

export function makeMe(overrides: Partial<Me> = {}): Me {
  return {
    user: makeUser(),
    workspaces: [
      { id: WS, name: "Main", kind: "internal", role: "owner" },
      { id: WS2, name: "Client A", kind: "client", role: "viewer" },
    ],
    ...overrides,
  };
}

export function makeWorkspace(overrides: Partial<Workspace> = {}): Workspace {
  return {
    id: WS,
    organization_id: "0190a000-0000-7000-8000-0000000000bb",
    name: "Main",
    kind: "internal",
    currency: "INR",
    time_zone: "UTC",
    settings: {},
    archived_at: null,
    created_at: "2026-10-01T00:00:00Z",
    role: "owner",
    fx_override_per_usd: null,
    lease_cap: null,
    dead_after_s: 120,
    stuck_after_min: 10,
    loop_threshold: 5,
    ...overrides,
  };
}

export function makeAgent(overrides: Partial<Agent> = {}): Agent {
  return {
    id: nextId(),
    name: "invoice-bot",
    framework: null,
    framework_version: null,
    sdk_version: null,
    connection: "sdk",
    status: "active",
    health: "unknown",
    last_seen_at: NOW,
    created_at: "2026-10-01T00:00:00Z",
    today_cost_usd: "0.00027000",
    today_runs: 3,
    running_runs: 0,
    failure_mode: "fail_open",
    status_cause: null,
    lifecycle: "short_lived",
    stopped_at: null,
    status_incident_id: null,
    health_settings: {
      dead_after_s: 120,
      stuck_after_min: 10,
      loop_threshold: 5,
      schedule_grace_min: 5,
      schedule: null,
      schedule_valid: true,
      next_due_at: null,
      overrides: { dead_after_s: null, stuck_after_min: null, loop_threshold: null },
    },
    status_changed_at: null,
    open_incidents: 0,
    pending_command: null,
    pending_approvals: 0,
    ...overrides,
  };
}

export function makeRun(overrides: Partial<Run> = {}): Run {
  return {
    id: nextId(),
    agent_id: nextId(),
    trace_id: "a".repeat(32),
    status: "succeeded",
    trigger: "demo",
    started_at: "2026-10-09T11:59:00Z",
    ended_at: "2026-10-09T11:59:10Z",
    duration_ms: 10_000,
    model_calls: 2,
    tool_calls: 1,
    tokens_in: 240,
    tokens_out: 60,
    cost_usd: "0.00007200",
    unpriced_spans: 0,
    error_summary: null,
    last_activity_at: "2026-10-09T11:59:10Z",
    ...overrides,
  };
}

export function makeSpan(overrides: Partial<Span> = {}): Span {
  return {
    span_id: nextSpanId(),
    parent_span_id: null,
    trace_id: "a".repeat(32),
    kind: "agent",
    name: "invoke_agent",
    provider: null,
    model: null,
    tool_name: null,
    status: "ok",
    start_time: "2026-10-09T11:59:00Z",
    duration_ms: 10_000,
    tokens_in: null,
    tokens_out: null,
    cost_usd: null,
    priced: false,
    tool_input_fp: null,
    attributes: {},
    truncated: false,
    ...overrides,
  };
}

export function makeApiKey(overrides: Partial<ApiKey> = {}): ApiKey {
  return {
    id: nextId(),
    name: "production",
    prefix: "ab12cd34",
    scopes: ["agent"],
    created_at: "2026-10-01T00:00:00Z",
    last_used_at: null,
    revoked_at: null,
    ...overrides,
  };
}

export function makePrice(overrides: Partial<Price> = {}): Price {
  return {
    id: nextId(),
    provider: "openai",
    model: "gpt-4o-mini",
    input_per_mtok_usd: "0.15000000",
    output_per_mtok_usd: "0.60000000",
    cached_input_per_mtok_usd: "0.07500000",
    cache_write_input_per_mtok_usd: null,
    source: "litellm",
    scope: "global",
    valid_from: "2000-01-01T00:00:00Z",
    ...overrides,
  };
}

export function makeOrgUser(overrides: Partial<OrgUser> = {}): OrgUser {
  return {
    id: nextId(),
    email: "member@example.com",
    role: "member",
    disabled_at: null,
    last_login_at: null,
    created_at: "2026-10-01T00:00:00Z",
    must_change_password: false,
    workspaces: [],
    ...overrides,
  };
}

export function page<T>(items: T[], next: string | null = null): Page<T> {
  return { items, next_cursor: next };
}

export function makeBudget(overrides: Partial<Budget> = {}): Budget {
  return {
    id: nextId(),
    scope: { kind: "workspace", agent_id: null, agent_name: null, agent_connection: null },
    period: "day",
    limit: "200.00",
    currency: "INR",
    soft_alert_pct: 80,
    action_on_exceed: "pause",
    spent: "152.3",
    reserved: "10.0000",
    percent: "76.2",
    period_start: "2026-10-09T18:30:00Z",
    period_end: "2026-10-10T18:30:00Z",
    state: "ok",
    created_at: "2026-10-01T00:00:00Z",
    ...overrides,
  };
}

export function makeIncident(overrides: Partial<Incident> = {}): Incident {
  return {
    id: nextId(),
    type: "budget_exceeded",
    severity: "critical",
    status: "open",
    summary: "Daily budget for the workspace exhausted: 201.37 INR of 200.00 INR",
    agent: null,
    run_id: null,
    opened_at: "2026-10-09T11:00:00Z",
    acknowledged_at: null,
    resolved_at: null,
    resolution: null,
    action_taken: "Paused the agent",
    notified_at: null,
    told: "nobody",
    ...overrides,
  };
}

export function makeCommand(overrides: Partial<Command> = {}): Command {
  return {
    id: nextId(),
    type: "pause",
    source: "dashboard",
    reason: null,
    issued_by_email: "owner@example.com",
    issued_at: "2026-10-09T11:59:00Z",
    acknowledged_at: "2026-10-09T11:59:03Z",
    incident_id: null,
    ...overrides,
  };
}

export function makeFx(overrides: Partial<Fx> = {}): Fx {
  return {
    currency: "INR",
    rate_per_usd: "88.71200000",
    source: "ecb",
    fetched_at: "2026-10-09T06:00:00Z",
    stale: false,
    lease_cap: null,
    default_lease_cap: "10",
    has_budgets: false,
    ...overrides,
  };
}

export function makeBotStatus(overrides: Partial<BotStatus> = {}): BotStatus {
  return {
    state: "polling",
    bot_username: "haltwatch_test_bot",
    detail: null,
    last_poll_at: NOW,
    responding: true,
    ...overrides,
  };
}

export function makeChannel(overrides: Partial<Channel> = {}): Channel {
  return {
    id: nextId(),
    type: "telegram",
    label: "@dhruvil",
    verified_at: "2026-10-11T09:00:00Z",
    enabled: true,
    delivery_error: null,
    delivery_error_at: null,
    ...overrides,
  };
}

export function makePreference(overrides: Partial<AlertPreference> = {}): AlertPreference {
  return {
    workspace: { id: WS, name: "Main" },
    role: "owner",
    receives: true,
    enabled: true,
    muted_types: ["budget_soft"],
    ...overrides,
  };
}

export function makeRule(overrides: Partial<ToolRule> = {}): ToolRule {
  return {
    id: nextId(),
    pattern: "send_email",
    action: "approve",
    timeout_s: 600,
    created_at: NOW,
    updated_at: NOW,
    created_by_email: "owner@example.com",
    ...overrides,
  };
}

export function makeApproval(overrides: Partial<Approval> = {}): Approval {
  return {
    id: nextId(),
    agent: { id: "agent-1", name: "mailer" },
    tool_name: "send_email",
    summary: 'to: "client@acme.com"',
    status: "pending",
    requested_at: NOW,
    expires_at: "2026-10-09T12:10:00Z",
    decided_at: null,
    decided_by_email: null,
    decided_via: null,
    reason: null,
    run_id: null,
    ...overrides,
  };
}
