import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Command, CommandAccepted, CommandType, Page } from "@/api/types";

export function useCommands(ws: string, agentId: string) {
  return useInfiniteQuery({
    queryKey: keys.commands(ws, agentId),
    queryFn: ({ pageParam }) =>
      api<Page<Command>>(`/api/workspaces/${ws}/agents/${agentId}/commands`, {
        query: { cursor: pageParam ?? undefined, limit: 20 },
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor,
  });
}

export function useSendCommand(ws: string, agentId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    // One key per click: a retried request is the same command, a second click is not.
    mutationFn: ({ type, reason }: { type: CommandType; reason?: string }) =>
      api<CommandAccepted>(`/api/workspaces/${ws}/agents/${agentId}/commands`, {
        method: "POST",
        body: { type, reason: reason || null, idempotency_key: crypto.randomUUID() },
      }),
    onSuccess: (result) => {
      queryClient.setQueryData(keys.agent(ws, agentId), result.agent);
      void queryClient.invalidateQueries({ queryKey: keys.commands(ws, agentId) });
      void queryClient.invalidateQueries({ queryKey: keys.agents(ws) });
      void queryClient.invalidateQueries({ queryKey: keys.incidentsAll(ws) });
      void queryClient.invalidateQueries({ queryKey: keys.runsAll(ws) });
    },
  });
}
