import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys, type RunFilters } from "@/api/keys";
import type { Page, Run, RunDetail } from "@/api/types";

export const RUNS_PAGE_SIZE = 50;

export function useRuns(workspaceId: string, filters: RunFilters) {
  return useInfiniteQuery({
    queryKey: keys.runs(workspaceId, filters),
    queryFn: ({ pageParam }) =>
      api<Page<Run>>(`/api/workspaces/${workspaceId}/runs`, {
        query: {
          agent_id: filters.agentId,
          status: filters.status,
          cursor: pageParam ?? undefined,
          limit: RUNS_PAGE_SIZE,
        },
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });
}

export function useRun(workspaceId: string, runId: string) {
  return useQuery({
    queryKey: keys.run(workspaceId, runId),
    queryFn: () => api<RunDetail>(`/api/workspaces/${workspaceId}/runs/${runId}`),
  });
}
