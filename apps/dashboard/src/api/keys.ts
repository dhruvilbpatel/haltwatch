import type { ApprovalFilters, IncidentFilters, RunStatus } from "@/api/types";

export interface RunFilters {
  agentId?: string;
  status?: RunStatus;
}

export interface CostParams {
  from: string;
  to: string;
  groupBy?: "agent";
}

/** Every workspace key starts with ["ws", workspaceId] so a workspace can be refreshed whole. */
export const keys = {
  me: ["me"] as const,
  workspaces: ["workspaces"] as const,
  channels: ["me", "channels"] as const,
  alertPreferences: ["me", "alert-preferences"] as const,
  alerting: (ws: string) => ["ws", ws, "alerting"] as const,
  workspace: (ws: string) => ["ws", ws] as const,
  workspaceInfo: (ws: string) => ["ws", ws, "info"] as const,
  agents: (ws: string) => ["ws", ws, "agents"] as const,
  agent: (ws: string, id: string) => ["ws", ws, "agent", id] as const,
  runsAll: (ws: string) => ["ws", ws, "runs"] as const,
  runs: (ws: string, filters: RunFilters) => ["ws", ws, "runs", filters] as const,
  run: (ws: string, id: string) => ["ws", ws, "run", id] as const,
  costsAll: (ws: string) => ["ws", ws, "costs"] as const,
  costs: (ws: string, params: CostParams) => ["ws", ws, "costs", params] as const,
  prices: (ws: string, model: string) => ["ws", ws, "prices", model] as const,
  pricesAll: (ws: string) => ["ws", ws, "prices"] as const,
  priceStatus: (ws: string) => ["ws", ws, "price-status"] as const,
  apiKeys: (ws: string) => ["ws", ws, "api-keys"] as const,
  members: (ws: string) => ["ws", ws, "members"] as const,
  budgets: (ws: string) => ["ws", ws, "budgets"] as const,
  cronPreview: (ws: string, schedule: string) => ["ws", ws, "cron-preview", schedule] as const,
  incidentsAll: (ws: string) => ["ws", ws, "incidents"] as const,
  incidents: (ws: string, filters: IncidentFilters) => ["ws", ws, "incidents", filters] as const,
  incident: (ws: string, id: string) => ["ws", ws, "incident", id] as const,
  incidentSummary: (ws: string) => ["ws", ws, "incident-summary"] as const,
  toolRules: (ws: string, agentId: string) => ["ws", ws, "tool-rules", agentId] as const,
  toolNames: (ws: string, agentId: string) => ["ws", ws, "tool-names", agentId] as const,
  approvalsAll: (ws: string) => ["ws", ws, "approvals"] as const,
  approvals: (ws: string, filters: ApprovalFilters) => ["ws", ws, "approvals", filters] as const,
  approval: (ws: string, id: string) => ["ws", ws, "approval", id] as const,
  approvalSummary: (ws: string) => ["ws", ws, "approval-summary"] as const,
  commandsAll: (ws: string) => ["ws", ws, "commands"] as const,
  commands: (ws: string, agentId: string) => ["ws", ws, "commands", agentId] as const,
  fx: (ws: string) => ["ws", ws, "fx"] as const,
  orgUsers: ["org", "users"] as const,
  orgWorkspaces: ["org", "workspaces"] as const,
};
