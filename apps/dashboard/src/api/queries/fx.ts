import { useQuery } from "@tanstack/react-query";
import { api } from "@/api/client";
import { keys } from "@/api/keys";
import type { Fx } from "@/api/types";

export function useFx(ws: string) {
  return useQuery({ queryKey: keys.fx(ws), queryFn: () => api<Fx>(`/api/workspaces/${ws}/fx`) });
}
