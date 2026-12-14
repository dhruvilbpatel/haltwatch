export type Uuid = string;
export type DecimalString = string;
export type IsoDateTime = string;

export type OrgRole = "owner" | "member";
export type WorkspaceRole = "owner" | "viewer";

export interface User {
  id: Uuid;
  organization_id: Uuid;
  email: string;
  role: OrgRole;
  must_change_password: boolean;
}

export interface Membership {
  id: Uuid;
  name: string;
  kind: string;
  role: WorkspaceRole;
}

export interface Me {
  user: User;
  workspaces: Membership[];
}

export interface Workspace {
  id: Uuid;
  organization_id: Uuid;
  name: string;
  kind: string;
  currency: string;
  time_zone: string;
  settings: Record<string, unknown>;
  archived_at: IsoDateTime | null;
  created_at: IsoDateTime;
  role: WorkspaceRole;
  fx_override_per_usd: DecimalString | null;
  lease_cap: DecimalString | null;
  dead_after_s: number;
  stuck_after_min: number;
  loop_threshold: number;
}

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

export const RUN_STATUSES = ["running", "succeeded", "failed", "stopped", "abandoned"] as const;
export type RunStatus = (typeof RUN_STATUSES)[number];

export interface Run {
  id: Uuid;
  agent_id: Uuid;
  trace_id: string;
  status: RunStatus;
  trigger: string | null;
  started_at: IsoDateTime;
  ended_at: IsoDateTime | null;
  duration_ms: number | null;
  model_calls: number;
  tool_calls: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: DecimalString;
  unpriced_spans: number;
  error_summary: string | null;
  last_activity_at: IsoDateTime;
}

export type SpanKind = "agent" | "model" | "tool" | "handoff" | "other";

export interface Span {
  span_id: string;
  parent_span_id: string | null;
  trace_id: string;
  kind: SpanKind;
  name: string;
  provider: string | null;
  model: string | null;
  tool_name: string | null;
  status: "ok" | "error" | "unset";
  start_time: IsoDateTime;
  duration_ms: number | null;
  tokens_in: number | null;
  tokens_out: number | null;
  cost_usd: DecimalString | null;
  priced: boolean;
  tool_input_fp: string | null;
  attributes: Record<string, unknown>;
  truncated: boolean;
}

export interface RunDetail {
  run: Run;
  spans: Span[];
  spans_truncated: boolean;
}

export interface CostRow {
  day: string;
  agent_id: Uuid | null;
  cost_usd: DecimalString;
  tokens_in: number;
  tokens_out: number;
  runs: number;
}

export interface CostReport {
  currency: "USD";
  time_zone: string;
  rows: CostRow[];
}

export interface Price {
  id: Uuid;
  provider: string;
  model: string;
  input_per_mtok_usd: DecimalString;
  output_per_mtok_usd: DecimalString;
  cached_input_per_mtok_usd: DecimalString | null;
  cache_write_input_per_mtok_usd: DecimalString | null;
  source: string;
  scope: "global" | "workspace";
  valid_from: IsoDateTime;
}

export interface PriceStatus {
  last_refreshed_at: IsoDateTime | null;
  refresh_every_hours: number;
}

export interface PriceRefresh extends PriceStatus {
  changed: number;
}

export interface PriceOverrideInput {
  provider: string;
  model: string;
  input_per_mtok_usd: DecimalString;
  output_per_mtok_usd: DecimalString;
  cached_input_per_mtok_usd: DecimalString | null;
  cache_write_input_per_mtok_usd: DecimalString | null;
}

export interface ApiKey {
  id: Uuid;
  name: string;
  prefix: string;
  scopes: string[];
  created_at: IsoDateTime;
  last_used_at: IsoDateTime | null;
  revoked_at: IsoDateTime | null;
}

export interface ApiKeyCreated extends ApiKey {
  key: string;
}

export interface WorkspaceMember {
  user_id: Uuid;
  email: string;
  role: WorkspaceRole;
  disabled: boolean;
}

export interface OrgUserWorkspace {
  workspace_id: Uuid;
  name: string;
  role: WorkspaceRole;
}

export interface OrgUser {
  id: Uuid;
  email: string;
  role: OrgRole;
  disabled_at: IsoDateTime | null;
  last_login_at: IsoDateTime | null;
  created_at: IsoDateTime;
  must_change_password: boolean;
  workspaces: OrgUserWorkspace[];
}

export interface OrgUserCreated {
  user: OrgUser;
  temporary_password: string;
}

export interface TemporaryPassword {
  temporary_password: string;
}

export interface OrgWorkspace {
  id: Uuid;
  name: string;
}

export type AgentStatus = "active" | "paused" | "killed" | "archived";
export type FailureMode = "fail_open" | "fail_closed";
export type CommandType = "pause" | "resume" | "kill";

export interface PendingCommand {
  id: Uuid;
  type: CommandType;
  issued_at: IsoDateTime;
}

export type AgentHealth = "healthy" | "stuck" | "dead" | "stopped" | "unknown";
export type Lifecycle = "short_lived" | "always_on" | "scheduled";

export interface HealthSettings {
  dead_after_s: number;
  stuck_after_min: number;
  loop_threshold: number;
  schedule_grace_min: number;
  schedule: string | null;
  schedule_valid: boolean;
  next_due_at: IsoDateTime | null;
  overrides: {
    dead_after_s: number | null;
    stuck_after_min: number | null;
    loop_threshold: number | null;
  };
}

export interface CronPreview {
  next_runs: IsoDateTime[];
}

export interface Agent {
  id: Uuid;
  name: string;
  framework: string | null;
  framework_version: string | null;
  sdk_version: string | null;
  connection: string;
  status: AgentStatus;
  health: AgentHealth;
  lifecycle: Lifecycle;
  stopped_at: IsoDateTime | null;
  last_seen_at: IsoDateTime | null;
  created_at: IsoDateTime;
  today_cost_usd: DecimalString;
  today_runs: number;
  running_runs: number;
  failure_mode: FailureMode;
  status_cause: "manual" | "budget" | "loop" | null;
  status_incident_id: Uuid | null;
  health_settings: HealthSettings;
  status_changed_at: IsoDateTime | null;
  open_incidents: number;
  pending_command: PendingCommand | null;
  pending_approvals: number;
}

export type BudgetPeriod = "run" | "day" | "month";
export type BudgetAction = "pause" | "kill" | "alert" | "stop_run";
export type BudgetState = "ok" | "soft_alert" | "exhausted";

export interface Budget {
  id: Uuid;
  scope: {
    kind: "workspace" | "agent";
    agent_id: Uuid | null;
    agent_name: string | null;
    agent_connection: string | null;
  };
  period: BudgetPeriod;
  limit: DecimalString;
  currency: string;
  soft_alert_pct: number;
  action_on_exceed: BudgetAction;
  spent: DecimalString | null;
  reserved: DecimalString | null;
  percent: DecimalString | null;
  period_start: IsoDateTime | null;
  period_end: IsoDateTime | null;
  state: BudgetState;
  created_at: IsoDateTime;
}

export interface BudgetInput {
  agent_id: Uuid | null;
  period: BudgetPeriod;
  limit: DecimalString;
  soft_alert_pct: number;
  action_on_exceed: BudgetAction;
}

export interface BudgetUpdate {
  limit?: DecimalString;
  soft_alert_pct?: number;
  action_on_exceed?: BudgetAction;
}

export const INCIDENT_STATUSES = ["open", "acknowledged", "resolved"] as const;
export type IncidentStatus = (typeof INCIDENT_STATUSES)[number];
export type IncidentSeverity = "info" | "warning" | "critical";
export const INCIDENT_TYPES = [
  "budget_exceeded",
  "agent_dead",
  "run_stuck",
  "schedule_missed",
  "loop_detected",
  "other",
] as const;
export type IncidentType = (typeof INCIDENT_TYPES)[number];

export interface Incident {
  id: Uuid;
  type: IncidentType;
  severity: IncidentSeverity;
  status: IncidentStatus;
  summary: string;
  agent: { id: Uuid; name: string } | null;
  run_id: Uuid | null;
  opened_at: IsoDateTime;
  acknowledged_at: IsoDateTime | null;
  resolved_at: IsoDateTime | null;
  resolution: "manual" | "period_reset" | "auto" | null;
  action_taken: string | null;
  notified_at: IsoDateTime | null;
  told: Told;
}

export interface IncidentEvent {
  id: Uuid;
  at: IsoDateTime;
  kind: "opened" | "action" | "acknowledged" | "resolved" | "note" | "notified";
  actor_type: "system" | "user" | "agent";
  actor_email: string | null;
  message: string;
}

export interface IncidentDetail {
  incident: Incident;
  details: Record<string, unknown>;
  events: IncidentEvent[];
  budget: {
    id: Uuid;
    period: BudgetPeriod;
    limit: DecimalString;
    currency: string;
    agent_id: Uuid | null;
  } | null;
  deliveries: Delivery[];
}

export interface IncidentSummary {
  open: number;
  acknowledged: number;
}

export interface IncidentFilters {
  status?: string; // comma list, e.g. "open,acknowledged"; undefined means all
  type?: IncidentType;
  agentId?: string;
}

export interface Command {
  id: Uuid;
  type: CommandType;
  source: "dashboard" | "system" | "telegram";
  reason: string | null;
  issued_by_email: string | null;
  issued_at: IsoDateTime;
  acknowledged_at: IsoDateTime | null;
  incident_id: Uuid | null;
}

export interface CommandAccepted {
  command: Command | null;
  changed: boolean;
  agent: Agent;
}

export interface Fx {
  currency: string;
  rate_per_usd: DecimalString | null;
  source: "identity" | "override" | "ecb" | "bundled" | null;
  fetched_at: IsoDateTime | null;
  stale: boolean;
  lease_cap: DecimalString | null;
  default_lease_cap: DecimalString | null;
  has_budgets: boolean;
}

// --- alerts and channels ----------------------------------------------------------

export type BotState = "off" | "starting" | "polling" | "conflict" | "unauthorized" | "error";

export interface BotStatus {
  state: BotState;
  bot_username: string | null;
  detail: string | null;
  last_poll_at: IsoDateTime | null;
  responding: boolean;
}

export interface Channel {
  id: Uuid;
  type: "telegram";
  label: string | null;
  verified_at: IsoDateTime | null;
  enabled: boolean;
  delivery_error: string | null;
  delivery_error_at: IsoDateTime | null;
}

export interface Channels {
  channels: Channel[];
  bot: BotStatus;
}

export interface LinkCode {
  code: string;
  expires_at: IsoDateTime;
  deep_link: string;
}

export const PREFERENCE_KEYS = [
  "budget_exceeded",
  "budget_soft",
  "agent_dead",
  "run_stuck",
  "schedule_missed",
  "loop_detected",
  "other",
] as const;
export type PreferenceKey = (typeof PREFERENCE_KEYS)[number];

export interface AlertPreference {
  workspace: { id: Uuid; name: string };
  role: WorkspaceRole;
  receives: boolean;
  enabled: boolean;
  muted_types: PreferenceKey[];
}

export interface AlertPreferences {
  types: { key: PreferenceKey; label: string }[];
  workspaces: AlertPreference[];
}

export interface Alerting {
  owners_total: number;
  owners_linked: number;
  bot_state: BotState;
  bot_responding: boolean;
}

export type Told = "sent" | "pending" | "failed" | "nobody" | "digest";

export interface Delivery {
  user_email: string;
  channel_type: string;
  kind: "alert" | "reply" | "digest" | "test" | "system" | "approval";
  status: "pending" | "sent" | "failed" | "skipped" | "digested";
  attempts: number;
  sent_at: IsoDateTime | null;
  edited_at: IsoDateTime | null;
  last_error: string | null;
}

export type RuleAction = "allow" | "deny" | "approve";

export interface ToolRule {
  id: Uuid;
  pattern: string;
  action: RuleAction;
  timeout_s: number;
  created_at: IsoDateTime;
  updated_at: IsoDateTime;
  created_by_email: string | null;
}

export interface ToolRules {
  rules: ToolRule[];
  sdk: boolean;
  failure_mode: "fail_open" | "fail_closed";
  owners_linked: number;
}

export type ApprovalStatus = "pending" | "approved" | "denied" | "expired";

export interface Approval {
  id: Uuid;
  agent: { id: Uuid; name: string };
  tool_name: string;
  summary: string;
  status: ApprovalStatus;
  requested_at: IsoDateTime;
  expires_at: IsoDateTime;
  decided_at: IsoDateTime | null;
  decided_by_email: string | null;
  decided_via: "dashboard" | "telegram" | "system" | null;
  reason: string | null;
  run_id: Uuid | null;
}

export interface ApprovalDetail {
  approval: Approval;
  preview: Record<string, unknown> | null;
  preview_wiped_at: IsoDateTime | null;
  rule_pattern: string;
  timeout_s: number;
  trace_id: string | null;
  waiting_seen_at: IsoDateTime | null;
  deliveries: Delivery[];
}

export interface ApprovalFilters {
  tab: "pending" | "history";
  agentId?: string;
  runId?: string;
}
