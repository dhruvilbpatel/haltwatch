import { agentLiveState, IDLE_WINDOW_MS } from "@/lib/agent-state";

const now = Date.parse("2026-10-09T12:00:00Z");

test("running wins over everything", () => {
  expect(agentLiveState({ running_runs: 2, last_seen_at: null }, now)).toBe("running");
});

test("idle within a day of being seen, quiet after", () => {
  const recent = new Date(now - IDLE_WINDOW_MS + 1000).toISOString();
  const old = new Date(now - IDLE_WINDOW_MS - 1000).toISOString();
  expect(agentLiveState({ running_runs: 0, last_seen_at: recent }, now)).toBe("idle");
  expect(agentLiveState({ running_runs: 0, last_seen_at: old }, now)).toBe("quiet");
  expect(agentLiveState({ running_runs: 0, last_seen_at: null }, now)).toBe("quiet");
});
