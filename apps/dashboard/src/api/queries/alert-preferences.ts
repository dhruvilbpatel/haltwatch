import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { AlertPreference, AlertPreferences, PreferenceKey } from "@/api/types";

export function useAlertPreferences() {
  return useQuery({
    queryKey: keys.alertPreferences,
    queryFn: () => api<AlertPreferences>("/api/me/alert-preferences"),
  });
}

export function useUpdateAlertPreference() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      workspaceId,
      enabled,
      muted_types,
    }: {
      workspaceId: string;
      enabled: boolean;
      muted_types: PreferenceKey[];
    }) =>
      api<AlertPreference>(`/api/me/alert-preferences/${workspaceId}`, {
        method: "PUT",
        body: { enabled, muted_types },
      }),
    onSuccess: (row) => {
      queryClient.setQueryData<AlertPreferences>(keys.alertPreferences, (old) =>
        old
          ? {
              ...old,
              workspaces: old.workspaces.map((w) =>
                w.workspace.id === row.workspace.id ? row : w,
              ),
            }
          : old,
      );
    },
  });
}
