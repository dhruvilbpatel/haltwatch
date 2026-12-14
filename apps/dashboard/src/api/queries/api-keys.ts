import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { ApiKey, ApiKeyCreated } from "@/api/types";

export function useApiKeys(workspaceId: string) {
  return useQuery({
    queryKey: keys.apiKeys(workspaceId),
    queryFn: () => api<ApiKey[]>(`/api/workspaces/${workspaceId}/api-keys`),
  });
}

export function useCreateApiKey(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (name: string) =>
      api<ApiKeyCreated>(`/api/workspaces/${workspaceId}/api-keys`, {
        method: "POST",
        body: { name },
      }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.apiKeys(workspaceId) }),
  });
}

export function useRevokeApiKey(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (keyId: string) =>
      api<ApiKey>(`/api/workspaces/${workspaceId}/api-keys/${keyId}/revoke`, { method: "POST" }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: keys.apiKeys(workspaceId) }),
  });
}
