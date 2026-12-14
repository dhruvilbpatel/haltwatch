import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Approval, ApprovalDetail, ApprovalFilters, Page } from "@/api/types";

export function useApprovals(ws: string, filters: ApprovalFilters, options: { enabled?: boolean } = {}) {
  return useInfiniteQuery({
    enabled: options.enabled ?? true,
    queryKey: keys.approvals(ws, filters),
    queryFn: ({ pageParam }) =>
      api<Page<Approval>>(`/api/workspaces/${ws}/approvals`, {
        query: {
          status: filters.tab === "pending" ? "pending" : "approved,denied,expired",
          agent_id: filters.agentId,
          run_id: filters.runId,
          cursor: pageParam ?? undefined,
          limit: 50,
        },
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });
}

export function useApproval(ws: string, id: string) {
  return useQuery({
    queryKey: keys.approval(ws, id),
    queryFn: () => api<ApprovalDetail>(`/api/workspaces/${ws}/approvals/${id}`),
  });
}

export function useApprovalSummary(ws: string | null) {
  return useQuery({
    queryKey: keys.approvalSummary(ws ?? ""),
    queryFn: () => api<{ pending: number }>(`/api/workspaces/${ws}/approvals/summary`),
    enabled: ws !== null,
  });
}

function useDecision(ws: string, path: "approve" | "deny") {
  const queryClient = useQueryClient();
  const refresh = (id: string) => {
    void queryClient.invalidateQueries({ queryKey: keys.approval(ws, id) });
    void queryClient.invalidateQueries({ queryKey: keys.approvalsAll(ws) });
    void queryClient.invalidateQueries({ queryKey: keys.approvalSummary(ws) });
    void queryClient.invalidateQueries({ queryKey: keys.agents(ws) });
  };
  return useMutation({
    mutationFn: ({ id, reason }: { id: string; reason?: string }) =>
      api<ApprovalDetail>(`/api/workspaces/${ws}/approvals/${id}/${path}`, {
        method: "POST",
        body: path === "deny" ? { reason: reason || null } : undefined,
      }),
    onSettled: (_data, _error, variables) => refresh(variables.id), // a 409 refreshes too
  });
}

export const useApprove = (ws: string) => useDecision(ws, "approve");
export const useDeny = (ws: string) => useDecision(ws, "deny");
