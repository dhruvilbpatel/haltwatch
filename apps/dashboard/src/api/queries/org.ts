import { type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type {
  OrgRole,
  OrgUser,
  OrgUserCreated,
  OrgWorkspace,
  TemporaryPassword,
  WorkspaceRole,
} from "@/api/types";

function refreshPeople(queryClient: QueryClient): void {
  void queryClient.invalidateQueries({ queryKey: keys.orgUsers });
  void queryClient.invalidateQueries({
    predicate: (query) => query.queryKey[0] === "ws" && query.queryKey[2] === "members",
  });
}

export function useOrgUsers(enabled = true) {
  return useQuery({
    queryKey: keys.orgUsers,
    queryFn: () => api<OrgUser[]>("/api/org/users"),
    enabled,
  });
}

export function useOrgWorkspaces(enabled = true) {
  return useQuery({
    queryKey: keys.orgWorkspaces,
    queryFn: () => api<OrgWorkspace[]>("/api/org/workspaces"),
    enabled,
  });
}

export function useAddUser() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { email: string; role: OrgRole }) =>
      api<OrgUserCreated>("/api/org/users", { method: "POST", body: input }),
    onSuccess: () => refreshPeople(queryClient),
  });
}

export function useSetWorkspaceRole() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { userId: string; workspaceId: string; role: WorkspaceRole }) =>
      api<void>(`/api/org/users/${input.userId}/workspaces/${input.workspaceId}`, {
        method: "PUT",
        body: { role: input.role },
      }),
    onSuccess: () => refreshPeople(queryClient),
  });
}

export function useRemoveFromWorkspace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { userId: string; workspaceId: string }) =>
      api<void>(`/api/org/users/${input.userId}/workspaces/${input.workspaceId}`, {
        method: "DELETE",
      }),
    onSuccess: () => refreshPeople(queryClient),
  });
}

export function useResetPassword() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (userId: string) =>
      api<TemporaryPassword>(`/api/org/users/${userId}/reset-password`, { method: "POST" }),
    onSuccess: () => refreshPeople(queryClient),
  });
}

export function useSetUserDisabled() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { userId: string; disabled: boolean }) =>
      api<OrgUser>(`/api/org/users/${input.userId}/${input.disabled ? "disable" : "enable"}`, {
        method: "POST",
      }),
    onSuccess: () => refreshPeople(queryClient),
  });
}
