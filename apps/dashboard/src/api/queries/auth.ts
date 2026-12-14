import { queryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Me, User } from "@/api/types";

export const meQuery = queryOptions({
  queryKey: keys.me,
  queryFn: () => api<Me>("/api/auth/me"),
  staleTime: 60_000,
});

export function useMe() {
  return useQuery(meQuery);
}

export function useLogin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { email: string; password: string }) =>
      api<User>("/api/auth/login", { method: "POST", body: input }),
    onSuccess: () => queryClient.removeQueries(),
  });
}

export function useLogout() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api<void>("/api/auth/logout", { method: "POST" }),
    onSettled: () => queryClient.clear(),
  });
}

export function useChangePassword() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { current_password: string; new_password: string }) =>
      api<void>("/api/auth/password", { method: "POST", body: input }),
    onSuccess: async () => {
      // Clear the flag in the cache first: the router reads the cached `me` synchronously,
      // and must not bounce the user back to this page while the refetch is in flight.
      queryClient.setQueryData<Me>(keys.me, (me) =>
        me ? { ...me, user: { ...me.user, must_change_password: false } } : me,
      );
      await queryClient.invalidateQueries({ queryKey: keys.me });
    },
  });
}
