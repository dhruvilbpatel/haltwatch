import { queryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Alerting, Workspace, WorkspaceMember } from "@/api/types";

export function workspaceQuery(workspaceId: string) {
  return queryOptions({
    queryKey: keys.workspaceInfo(workspaceId),
    queryFn: () => api<Workspace>(`/api/workspaces/${workspaceId}`),
  });
}

export function useWorkspace(workspaceId: string) {
  return useQuery(workspaceQuery(workspaceId));
}

export interface WorkspaceChanges {
  name?: string;
  time_zone?: string;
  currency?: string;
  fx_override_per_usd?: string | null;
  lease_cap?: string | null;
  dead_after_s?: number;
  stuck_after_min?: number;
  loop_threshold?: number;
}

export function useUpdateWorkspace(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (changes: WorkspaceChanges) =>
      api<Workspace>(`/api/workspaces/${workspaceId}`, { method: "PATCH", body: changes }),
    onSuccess: (workspace) => {
      queryClient.setQueryData(keys.workspaceInfo(workspaceId), workspace);
      void queryClient.invalidateQueries({ queryKey: keys.me });
      void queryClient.invalidateQueries({ queryKey: keys.costsAll(workspaceId) });
      void queryClient.invalidateQueries({ queryKey: keys.fx(workspaceId) });
      // Effective health thresholds change with the workspace defaults.
      void queryClient.invalidateQueries({ queryKey: keys.agents(workspaceId) });
      void queryClient.invalidateQueries({ queryKey: ["ws", workspaceId, "agent"] });
    },
  });
}

export function useArchiveWorkspace(workspaceId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api<Workspace>(`/api/workspaces/${workspaceId}/archive`, { method: "POST" }),
    onSuccess: async () => {
      queryClient.removeQueries({ queryKey: keys.workspace(workspaceId) });
      await queryClient.invalidateQueries({ queryKey: keys.me });
    },
  });
}

export function useCreateWorkspace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { name: string; time_zone: string }) =>
      api<Workspace>("/api/workspaces", { method: "POST", body: input }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: keys.me });
      void queryClient.invalidateQueries({ queryKey: keys.orgWorkspaces });
    },
  });
}

export function useWorkspaceMembers(workspaceId: string) {
  return useQuery({
    queryKey: keys.members(workspaceId),
    queryFn: () => api<WorkspaceMember[]>(`/api/workspaces/${workspaceId}/members`),
  });
}

export function useAlerting(workspaceId: string, enabled = true) {
  return useQuery({
    queryKey: keys.alerting(workspaceId),
    queryFn: () => api<Alerting>(`/api/workspaces/${workspaceId}/alerting`),
    enabled,
  });
}
