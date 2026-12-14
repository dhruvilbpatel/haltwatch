import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Page, Price, PriceOverrideInput, PriceRefresh, PriceStatus } from "@/api/types";

export function usePrices(workspaceId: string, model: string) {
  return useInfiniteQuery({
    queryKey: keys.prices(workspaceId, model),
    queryFn: ({ pageParam }) =>
      api<Page<Price>>(`/api/workspaces/${workspaceId}/model-prices`, {
        query: { model: model || undefined, cursor: pageParam ?? undefined, limit: 50 },
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });
}

export function useSetOverride(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: PriceOverrideInput) =>
      api<Price>(`/api/workspaces/${workspaceId}/model-prices/overrides`, {
        method: "PUT",
        body: input,
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.pricesAll(workspaceId) }),
  });
}

export function useDeleteOverride(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (priceId: string) =>
      api<void>(`/api/workspaces/${workspaceId}/model-prices/overrides/${priceId}`, {
        method: "DELETE",
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.pricesAll(workspaceId) }),
  });
}

export function usePriceStatus(workspaceId: string) {
  return useQuery({
    queryKey: keys.priceStatus(workspaceId),
    queryFn: () => api<PriceStatus>(`/api/workspaces/${workspaceId}/model-prices/status`),
  });
}

export function useRefreshPrices(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      api<PriceRefresh>(`/api/workspaces/${workspaceId}/model-prices/refresh`, { method: "POST" }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: keys.pricesAll(workspaceId) });
      void queryClient.invalidateQueries({ queryKey: keys.priceStatus(workspaceId) });
    },
  });
}
