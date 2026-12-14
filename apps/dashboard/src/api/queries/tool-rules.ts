import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { RuleAction, ToolRule, ToolRules } from "@/api/types";

export interface RuleInput {
  pattern: string;
  action: RuleAction;
  timeout_s?: number;
}

const base = (ws: string, agentId: string) => `/api/workspaces/${ws}/agents/${agentId}`;

export function useToolRules(ws: string, agentId: string) {
  return useQuery({
    queryKey: keys.toolRules(ws, agentId),
    queryFn: () => api<ToolRules>(`${base(ws, agentId)}/tool-rules`),
  });
}

export function useToolNames(ws: string, agentId: string, enabled: boolean) {
  return useQuery({
    queryKey: keys.toolNames(ws, agentId),
    queryFn: () => api<{ names: string[] }>(`${base(ws, agentId)}/tool-names`),
    enabled,
  });
}

function useRuleMutation<T>(ws: string, agentId: string, fn: (input: T) => Promise<unknown>) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: fn,
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: keys.toolRules(ws, agentId),
      });
    },
  });
}

export const useCreateToolRule = (ws: string, agentId: string) =>
  useRuleMutation(ws, agentId, (input: RuleInput) =>
    api<ToolRule>(`${base(ws, agentId)}/tool-rules`, {
      method: "POST",
      body: input,
    }),
  );

export const useUpdateToolRule = (ws: string, agentId: string) =>
  useRuleMutation(ws, agentId, ({ id, ...changes }: Partial<RuleInput> & { id: string }) =>
    api<ToolRule>(`${base(ws, agentId)}/tool-rules/${id}`, {
      method: "PATCH",
      body: changes,
    }),
  );

export const useDeleteToolRule = (ws: string, agentId: string) =>
  useRuleMutation(ws, agentId, (id: string) =>
    api<void>(`${base(ws, agentId)}/tool-rules/${id}`, { method: "DELETE" }),
  );
