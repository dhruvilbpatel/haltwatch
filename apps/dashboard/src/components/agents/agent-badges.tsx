import type { AgentHealth } from "@/api/types";
import { Badge } from "@/components/ui/badge";
import type { AgentLiveState } from "@/lib/agent-state";
import { formatRelative } from "@/lib/format";
import { cn } from "@/lib/utils";

const STATE_LABEL: Record<AgentLiveState, string> = {
  running: "Running",
  idle: "Idle",
  quiet: "Quiet",
};

const STATE_DOT: Record<AgentLiveState, string> = {
  running: "bg-agent-running animate-pulse",
  idle: "bg-agent-idle",
  quiet: "bg-agent-quiet",
};

export function AgentStateBadge({ state }: { state: AgentLiveState }) {
  return (
    <Badge variant="outline" className="gap-1.5">
      <span aria-hidden className={cn("size-2 rounded-full", STATE_DOT[state])} />
      {STATE_LABEL[state]}
    </Badge>
  );
}

const HEALTH_LABEL: Record<AgentHealth, string> = {
  healthy: "Healthy",
  stuck: "Stuck",
  dead: "Dead",
  stopped: "Stopped",
  unknown: "Unknown",
};

const HEALTH_DOT: Record<AgentHealth, string> = {
  healthy: "bg-health-healthy",
  stuck: "bg-health-stuck",
  dead: "bg-health-dead",
  stopped: "bg-health-stopped",
  unknown: "border border-muted-foreground",
};

/** What the health checks last concluded. The label always shows. */
export function HealthBadge({
  health,
  lastSeenAt,
  now,
}: {
  health: AgentHealth;
  lastSeenAt: string | null;
  now: number;
}) {
  const title = lastSeenAt ? `Last seen ${formatRelative(lastSeenAt, now)}` : "Never connected";
  return (
    <Badge variant="outline" className="gap-1.5" title={title}>
      <span aria-hidden className={cn("size-2 rounded-full", HEALTH_DOT[health])} />
      {HEALTH_LABEL[health]}
    </Badge>
  );
}

export function ConnectionBadge({ connection }: { connection: string }) {
  const label = connection === "sdk" ? "SDK" : connection === "otel" ? "OTel" : connection;
  return <Badge variant="secondary">{label}</Badge>;
}

const CONTROL_LABEL: Record<string, string> = {
  paused: "Paused",
  killed: "Killed",
  archived: "Archived",
};

/** Nothing shows for "active". A budget or loop pause says so. */
export function ControlStatusBadge({ status, cause }: { status: string; cause?: string | null }) {
  if (status === "active") return null;
  const label = CONTROL_LABEL[status] ?? status;
  return (
    <Badge variant="destructive">
      {status === "paused" && (cause === "budget" || cause === "loop")
        ? `${label} · ${cause}`
        : label}
    </Badge>
  );
}
