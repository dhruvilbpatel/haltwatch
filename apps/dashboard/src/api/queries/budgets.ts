import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Budget, BudgetInput, BudgetUpdate } from "@/api/types";

function refresh(queryClient: QueryClient, ws: string) {
  void queryClient.invalidateQueries({ queryKey: keys.budgets(ws) });
  void queryClient.invalidateQueries({ queryKey: keys.agents(ws) });
  void queryClient.invalidateQueries({ queryKey: keys.incidentsAll(ws) });
  void queryClient.invalidateQueries({ queryKey: keys.incidentSummary(ws) });
  void queryClient.invalidateQueries({ queryKey: keys.fx(ws) });
}

export function useBudgets(ws: string) {
  return useQuery({
    queryKey: keys.budgets(ws),
    queryFn: () => api<Budget[]>(`/api/workspaces/${ws}/budgets`),
  });
}

export function useCreateBudget(ws: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: BudgetInput) =>
      api<Budget>(`/api/workspaces/${ws}/budgets`, { method: "POST", body: input }),
    onSuccess: () => refresh(queryClient, ws),
  });
}

export function useUpdateBudget(ws: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, changes }: { id: string; changes: BudgetUpdate }) =>
      api<Budget>(`/api/workspaces/${ws}/budgets/${id}`, { method: "PATCH", body: changes }),
    onSuccess: () => refresh(queryClient, ws),
  });
}

export function useDeleteBudget(ws: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      api<void>(`/api/workspaces/${ws}/budgets/${id}`, { method: "DELETE" }),
    onSuccess: () => refresh(queryClient, ws),
  });
}
