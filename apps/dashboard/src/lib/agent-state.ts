export type AgentLiveState = "running" | "idle" | "quiet";

export const IDLE_WINDOW_MS = 24 * 60 * 60 * 1000;

/** Derived, never stored (spec section 4): running > seen within a day > quiet. */
export function agentLiveState(
  agent: { running_runs: number; last_seen_at: string | null },
  nowMs: number,
): AgentLiveState {
  if (agent.running_runs > 0) return "running";
  if (agent.last_seen_at && nowMs - Date.parse(agent.last_seen_at) <= IDLE_WINDOW_MS) {
    return "idle";
  }
  return "quiet";
}
