import type { IncidentStatus, IncidentType } from "@/api/types";

export const TYPE_LABEL: Record<IncidentType, string> = {
  budget_exceeded: "Budget exceeded",
  agent_dead: "Agent dead",
  run_stuck: "Run stuck",
  schedule_missed: "Schedule missed",
  loop_detected: "Loop detected",
  other: "Other",
};

export const STATUS_LABEL: Record<IncidentStatus, string> = {
  open: "Open",
  acknowledged: "Acknowledged",
  resolved: "Resolved",
};

export const STATUS_FILTERS = ["active", "open", "acknowledged", "resolved", "all"] as const;
export type StatusFilter = (typeof STATUS_FILTERS)[number];

export const STATUS_FILTER_LABEL: Record<StatusFilter, string> = {
  active: "Open and acknowledged",
  open: "Open",
  acknowledged: "Acknowledged",
  resolved: "Resolved",
  all: "All",
};

/** The API's `status` parameter for a filter; undefined means every status. */
export function statusQuery(filter: StatusFilter): string | undefined {
  if (filter === "all") return undefined;
  return filter === "active" ? "open,acknowledged" : filter;
}

export const TYPE_HELP: Record<IncidentType, string> = {
  budget_exceeded: "A budget ran out.",
  agent_dead: "The agent stopped checking in for longer than its dead-after time.",
  run_stuck: "A run made no progress for longer than its stuck-after time.",
  schedule_missed: "A scheduled run didn't start within its grace period.",
  loop_detected: "The agent called the same tool with the same input too many times in one run.",
  other: "Something else Haltwatch noticed.",
};
