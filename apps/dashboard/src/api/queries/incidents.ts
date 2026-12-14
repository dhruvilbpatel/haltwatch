import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type {
  Incident,
  IncidentDetail,
  IncidentFilters,
  IncidentSummary,
  Page,
} from "@/api/types";

export function useIncidents(ws: string, filters: IncidentFilters) {
  return useInfiniteQuery({
    queryKey: keys.incidents(ws, filters),
    queryFn: ({ pageParam }) =>
      api<Page<Incident>>(`/api/workspaces/${ws}/incidents`, {
        query: {
          status: filters.status,
          type: filters.type,
          agent_id: filters.agentId,
          cursor: pageParam ?? undefined,
          limit: 50,
        },
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });
}

export function useIncident(ws: string, id: string) {
  return useQuery({
    queryKey: keys.incident(ws, id),
    queryFn: () => api<IncidentDetail>(`/api/workspaces/${ws}/incidents/${id}`),
  });
}

export function useIncidentSummary(ws: string | null) {
  return useQuery({
    queryKey: keys.incidentSummary(ws ?? ""),
    queryFn: () => api<IncidentSummary>(`/api/workspaces/${ws}/incidents/summary`),
    enabled: ws !== null,
  });
}

function useIncidentAction(ws: string, path: "acknowledge" | "resolve") {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, note }: { id: string; note?: string }) =>
      api<Incident>(`/api/workspaces/${ws}/incidents/${id}/${path}`, {
        method: "POST",
        body: path === "resolve" ? { note: note || null } : undefined,
      }),
    onSuccess: (incident) => {
      void queryClient.invalidateQueries({ queryKey: keys.incident(ws, incident.id) });
      void queryClient.invalidateQueries({ queryKey: keys.incidentsAll(ws) });
      void queryClient.invalidateQueries({ queryKey: keys.incidentSummary(ws) });
      void queryClient.invalidateQueries({ queryKey: keys.agents(ws) });
    },
  });
}

export const useAcknowledgeIncident = (ws: string) => useIncidentAction(ws, "acknowledge");
export const useResolveIncident = (ws: string) => useIncidentAction(ws, "resolve");
