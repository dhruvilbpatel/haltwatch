import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Channel, Channels, LinkCode } from "@/api/types";

export function useChannels(options: { pollWhileLinking?: boolean } = {}) {
  return useQuery({
    queryKey: keys.channels,
    queryFn: () => api<Channels>("/api/me/channels"),
    refetchInterval: options.pollWhileLinking ? 2_000 : 30_000,
  });
}

export function useCreateLinkCode() {
  return useMutation({
    mutationFn: () => api<LinkCode>("/api/me/channels/telegram/link-code", { method: "POST" }),
  });
}

export function useUpdateChannel() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      api<Channel>(`/api/me/channels/${id}`, { method: "PATCH", body: { enabled } }),
    onSuccess: () => void queryClient.invalidateQueries({ queryKey: keys.channels }),
  });
}

export function useUnlinkChannel() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api<void>(`/api/me/channels/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: keys.channels });
      void queryClient.invalidateQueries({ queryKey: ["ws"] }); // alerting banners
    },
  });
}

export function useSendTestMessage() {
  return useMutation({
    mutationFn: (id: string) =>
      api<{ queued: boolean }>(`/api/me/channels/${id}/test`, { method: "POST" }),
  });
}
