import { useEffect, useState } from "react";
import { queryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Agent, CronPreview, FailureMode, Lifecycle, Page } from "@/api/types";

// A workspace holds at most 100 agents, so one page of 200 is always all of them.
export function agentsQuery(workspaceId: string) {
  return queryOptions({
    queryKey: keys.agents(workspaceId),
    queryFn: () =>
      api<Page<Agent>>(`/api/workspaces/${workspaceId}/agents`, { query: { limit: 200 } }),
  });
}

export function useAgents(workspaceId: string) {
  return useQuery(agentsQuery(workspaceId));
}

export function useAgent(workspaceId: string, agentId: string) {
  return useQuery({
    queryKey: keys.agent(workspaceId, agentId),
    queryFn: () => api<Agent>(`/api/workspaces/${workspaceId}/agents/${agentId}`),
  });
}

export function useUpdateAgent(ws: string, agentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (changes: { failure_mode: FailureMode }) =>
      api<Agent>(`/api/workspaces/${ws}/agents/${agentId}`, { method: "PATCH", body: changes }),
    onSuccess: (agent) => {
      queryClient.setQueryData(keys.agent(ws, agentId), agent);
      void queryClient.invalidateQueries({ queryKey: keys.agents(ws) });
    },
  });
}

export interface HealthChanges {
  lifecycle?: Lifecycle;
  dead_after_s?: number | null;
  stuck_after_min?: number | null;
  loop_threshold?: number | null;
  schedule?: string | null;
  schedule_grace_min?: number;
}

export function useUpdateAgentHealth(ws: string, agentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (changes: HealthChanges) =>
      api<Agent>(`/api/workspaces/${ws}/agents/${agentId}/health`, {
        method: "PATCH",
        body: changes,
      }),
    onSuccess: (agent) => {
      queryClient.setQueryData(keys.agent(ws, agentId), agent);
      void queryClient.invalidateQueries({ queryKey: keys.agents(ws) });
      // Changing the lifecycle or schedule can resolve health incidents.
      void queryClient.invalidateQueries({ queryKey: keys.incidentsAll(ws) });
    },
  });
}

const PREVIEW_DEBOUNCE_MS = 400;

/** The next three run times for a cron expression, from the server (the one cron parser). */
export function useCronPreview(ws: string, schedule: string) {
  const [debounced, setDebounced] = useState(schedule.trim());
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(schedule.trim()), PREVIEW_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [schedule]);
  return useQuery({
    queryKey: keys.cronPreview(ws, debounced),
    queryFn: () =>
      api<CronPreview>(`/api/workspaces/${ws}/cron-preview`, {
        method: "POST",
        body: { schedule: debounced },
      }),
    enabled: debounced !== "",
    retry: false,
    staleTime: 5 * 60 * 1000,
  });
}
