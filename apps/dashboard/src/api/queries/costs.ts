import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { type CostParams, keys } from "@/api/keys";
import type { CostReport } from "@/api/types";

export function useCosts(workspaceId: string, params: CostParams) {
  return useQuery({
    queryKey: keys.costs(workspaceId, params),
    queryFn: () =>
      api<CostReport>(`/api/workspaces/${workspaceId}/costs`, {
        query: { from: params.from, to: params.to, group_by: params.groupBy },
      }),
  });
}
