import type { RunStatus } from "@/api/types";
import { Badge } from "@/components/ui/badge";
import { cn } from "@/lib/utils";

export const RUN_STATUS_LABEL: Record<RunStatus, string> = {
  running: "Running",
  succeeded: "Succeeded",
  failed: "Failed",
  stopped: "Stopped",
  abandoned: "Abandoned",
};

const DOT: Record<RunStatus, string> = {
  running: "bg-status-running animate-pulse",
  succeeded: "bg-status-succeeded",
  failed: "bg-status-failed",
  stopped: "bg-status-stopped",
  abandoned: "bg-status-abandoned",
};

export function RunStatusBadge({ status }: { status: RunStatus }) {
  return (
    <Badge variant="outline" className="gap-1.5">
      <span aria-hidden className={cn("size-2 rounded-full", DOT[status])} />
      {RUN_STATUS_LABEL[status]}
    </Badge>
  );
}
