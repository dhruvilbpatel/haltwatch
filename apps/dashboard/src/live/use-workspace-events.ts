import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ApiError, api } from "@/api/client";
import { keys } from "@/api/keys";
import { createTrailingThrottle } from "@/live/throttle";

export type LiveState = "off" | "connecting" | "open" | "closed" | "gone";

export interface ChangesEvent {
  agents?: string[];
  runs?: string[];
  incidents?: string[];
  approvals?: string[];
  budgets?: boolean;
  all?: boolean;
}

export const RECONNECT_DELAY_MS = 10_000;
export const SLOW_REFETCH_MS = 10_000;

export function invalidateWorkspace(queryClient: QueryClient, workspaceId: string): void {
  void queryClient.invalidateQueries({ queryKey: keys.workspace(workspaceId) });
}

export type Slow = (key: string, task: () => void) => void;
const immediately: Slow = (_key, task) => task();

/** Mark stale what a signal names; only queries on screen refetch (spec section 8). Costs
 * and budgets are expensive and go through `slow` (throttled). */
export function applyChanges(
  queryClient: QueryClient,
  workspaceId: string,
  data: ChangesEvent,
  slow: Slow = immediately,
): void {
  if (data.all) {
    invalidateWorkspace(queryClient, workspaceId);
    return;
  }
  const invalidate = (queryKey: readonly unknown[]) =>
    void queryClient.invalidateQueries({ queryKey });
  invalidate(keys.agents(workspaceId));
  for (const id of data.agents ?? []) {
    invalidate(keys.agent(workspaceId, id));
    invalidate(keys.commands(workspaceId, id));
    invalidate(keys.toolRules(workspaceId, id));
  }
  invalidate(keys.runsAll(workspaceId));
  for (const id of data.runs ?? []) invalidate(keys.run(workspaceId, id));
  if (data.incidents?.length) {
    invalidate(keys.incidentsAll(workspaceId));
    invalidate(keys.incidentSummary(workspaceId));
    invalidate(keys.alerting(workspaceId));
    for (const id of data.incidents) invalidate(keys.incident(workspaceId, id));
  }
  if (data.approvals?.length) {
    invalidate(keys.approvalsAll(workspaceId));
    invalidate(keys.approvalSummary(workspaceId));
    for (const id of data.approvals) invalidate(keys.approval(workspaceId, id));
  }
  slow("costs", () => invalidate(keys.costsAll(workspaceId)));
  if (data.budgets) slow("budgets", () => invalidate(keys.budgets(workspaceId)));
}

function parseChanges(raw: unknown): ChangesEvent | null {
  if (typeof raw !== "string") return null;
  try {
    const data: unknown = JSON.parse(raw);
    return typeof data === "object" && data !== null ? (data as ChangesEvent) : null;
  } catch {
    return null;
  }
}

export function useWorkspaceEvents(workspaceId: string | null): LiveState {
  const queryClient = useQueryClient();
  const [state, setState] = useState<LiveState>(workspaceId ? "connecting" : "off");

  useEffect(() => {
    if (!workspaceId) {
      setState("off");
      return;
    }
    let source: EventSource | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let hadError = false;
    let stopped = false;
    const throttle = createTrailingThrottle(SLOW_REFETCH_MS);

    const connect = () => {
      setState("connecting");
      const current = new EventSource(`/api/workspaces/${workspaceId}/events`);
      source = current;
      current.onopen = () => {
        setState("open");
        if (hadError) {
          hadError = false;
          invalidateWorkspace(queryClient, workspaceId); // we may have missed signals
        }
      };
      current.onerror = () => {
        hadError = true;
        if (current.readyState === EventSource.CLOSED) {
          setState("closed");
          current.close();
          if (stopped) return;
          // The server refused. A 404 means we lost access: stop, say so, refresh who we are.
          api(`/api/workspaces/${workspaceId}`)
            .then(() => {
              if (!stopped) retry = setTimeout(connect, RECONNECT_DELAY_MS);
            })
            .catch((error: unknown) => {
              if (stopped) return;
              if (error instanceof ApiError && error.status === 404) {
                stopped = true;
                setState("gone");
                void queryClient.invalidateQueries({ queryKey: keys.me });
              } else {
                retry = setTimeout(connect, RECONNECT_DELAY_MS);
              }
            });
        } else {
          setState("connecting"); // the browser reconnects on its own
        }
      };
      current.addEventListener("changes", (event) => {
        const data = parseChanges((event as MessageEvent).data);
        if (data) applyChanges(queryClient, workspaceId, data, throttle.run);
      });
      current.addEventListener("resync", () => invalidateWorkspace(queryClient, workspaceId));
    };

    connect();
    return () => {
      stopped = true;
      throttle.cancel();
      clearTimeout(retry);
      source?.close();
    };
  }, [workspaceId, queryClient]);

  return state;
}
