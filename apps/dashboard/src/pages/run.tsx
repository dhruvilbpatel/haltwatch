import { Link } from "@tanstack/react-router";
import { CircleAlertIcon, HandIcon, TriangleAlertIcon } from "lucide-react";
import { useState } from "react";
import { ApiError } from "@/api/client";
import { useApprovals } from "@/api/queries/approvals";
import { useAgents } from "@/api/queries/agents";
import { useRun } from "@/api/queries/runs";
import { NotFoundPage } from "@/components/common/not-found";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { Stat } from "@/components/common/stat";
import { RunStatusBadge } from "@/components/runs/run-status-badge";
import { runDuration } from "@/components/runs/runs-table";
import { SpanDetails } from "@/components/runs/span-details";
import { Waterfall } from "@/components/runs/waterfall";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDateTime, formatDuration, formatMoney, formatTokens } from "@/lib/format";
import { useNow } from "@/lib/use-now";

export function RunPage({ workspaceId, runId }: { workspaceId: string; runId: string }) {
  const detail = useRun(workspaceId, runId);
  const agents = useAgents(workspaceId);
  const waiting = useApprovals(
    workspaceId,
    { tab: "pending", runId },
    { enabled: detail.data?.run.status === "running" },
  );
  const now = useNow();
  const [selectedId, setSelectedId] = useState<string | null>(null);

  if (detail.isPending) return <Skeleton className="h-96 w-full" />;
  if (detail.isError) {
    if (detail.error instanceof ApiError && detail.error.status === 404) {
      return <NotFoundPage title="Run not found" />;
    }
    return <QueryError error={detail.error} onRetry={() => void detail.refetch()} />;
  }
  const { run, spans, spans_truncated: truncated } = detail.data;
  const agent = agents.data?.items.find((a) => a.id === run.agent_id);
  const waitingFor = waiting.data?.pages[0]?.items[0];
  const selected = spans.find((span) => span.span_id === selectedId) ?? null;

  return (
    <div className="grid gap-6">
      <PageHeader
        title={agent?.name ?? "Run"}
        description={
          <span className="flex flex-wrap items-center gap-2">
            <RunStatusBadge status={run.status} />
            <span>Started {formatDateTime(run.started_at)}</span>
            {run.trigger && <span>· trigger: {run.trigger}</span>}
            {agent && (
              <Link
                to="/w/$workspaceId/agents/$agentId"
                params={{ workspaceId, agentId: agent.id }}
                className="underline-offset-4 hover:underline"
              >
                · agent details
              </Link>
            )}
          </span>
        }
      />
      {run.status === "running" && waitingFor && (
        <Alert>
          <HandIcon aria-hidden />
          <AlertDescription className="flex flex-wrap items-center gap-2">
            <span>Waiting for approval: {waitingFor.tool_name}</span>
            <Link
              to="/w/$workspaceId/approvals/$approvalId"
              params={{ workspaceId, approvalId: waitingFor.id }}
              className="underline-offset-4 hover:underline"
            >
              Open the request
            </Link>
          </AlertDescription>
        </Alert>
      )}
      <div className="grid grid-cols-2 gap-3 md:grid-cols-5">
        <Stat label="Duration" value={formatDuration(runDuration(run, now))} />
        <Stat label="Model calls" value={run.model_calls} />
        <Stat label="Tool calls" value={run.tool_calls} />
        <Stat label="Tokens in / out" value={`${formatTokens(run.tokens_in)} / ${formatTokens(run.tokens_out)}`} />
        <Stat
          label="Cost"
          value={formatMoney(run.cost_usd)}
          hint={
            run.unpriced_spans > 0
              ? `${run.unpriced_spans} model call${run.unpriced_spans === 1 ? "" : "s"} without a price`
              : undefined
          }
        />
      </div>
      {run.error_summary && (
        <Alert variant="destructive">
          <CircleAlertIcon />
          <AlertTitle>{run.status === "stopped" ? "Haltwatch stopped the run" : "The run failed"}</AlertTitle>
          <AlertDescription>
            <p>{run.error_summary}</p>
          </AlertDescription>
        </Alert>
      )}
      {truncated && (
        <Alert>
          <TriangleAlertIcon />
          <AlertTitle>Showing the first 2,000 spans</AlertTitle>
          <AlertDescription>This run has more spans than the timeline can show.</AlertDescription>
        </Alert>
      )}
      <Waterfall
        run={run}
        spans={spans}
        selectedId={selectedId}
        onSelect={(span) => setSelectedId(span.span_id)}
      />
      <SpanDetails span={selected} workspaceId={workspaceId} onClose={() => setSelectedId(null)} />
    </div>
  );
}
