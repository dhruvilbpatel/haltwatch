import { Link } from "@tanstack/react-router";
import { TriangleAlertIcon } from "lucide-react";
import type { RunFilters } from "@/api/keys";
import { useAgents } from "@/api/queries/agents";
import { useRuns } from "@/api/queries/runs";
import type { Run } from "@/api/types";
import { EmptyState } from "@/components/common/empty-state";
import { LoadMore } from "@/components/common/load-more";
import { QueryError } from "@/components/common/query-error";
import { RunStatusBadge } from "@/components/runs/run-status-badge";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatDuration, formatMoney, formatRelative, formatTokensCompact } from "@/lib/format";
import { useNow } from "@/lib/use-now";

export function runDuration(run: Run, nowMs: number): number | null {
  if (run.status === "running") return Math.max(0, nowMs - Date.parse(run.started_at));
  return run.duration_ms;
}

function Unpriced({ count }: { count: number }) {
  const label = `${count} model call${count === 1 ? "" : "s"} without a price`;
  return (
    <span title={label} aria-label={label} className="ml-1 inline-flex text-status-stopped">
      <TriangleAlertIcon className="size-3.5" />
    </span>
  );
}

export function RunsTable({
  workspaceId,
  filters,
  showAgent = true,
}: {
  workspaceId: string;
  filters: RunFilters;
  showAgent?: boolean;
}) {
  const runs = useRuns(workspaceId, filters);
  const agents = useAgents(workspaceId);
  const now = useNow();
  const names = new Map((agents.data?.items ?? []).map((agent) => [agent.id, agent.name]));

  if (runs.isPending) return <Skeleton className="h-40 w-full" />;
  if (runs.isError) return <QueryError error={runs.error} onRetry={() => void runs.refetch()} />;
  const items = runs.data.pages.flatMap((p) => p.items);
  if (items.length === 0) {
    return (
      <EmptyState title="No runs yet">
        <p>Runs show up here within seconds of an agent reporting one.</p>
      </EmptyState>
    );
  }
  return (
    <div>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Started</TableHead>
            {showAgent && <TableHead>Agent</TableHead>}
            <TableHead>Status</TableHead>
            <TableHead className="text-right">Duration</TableHead>
            <TableHead className="text-right">Model calls</TableHead>
            <TableHead className="text-right">Tool calls</TableHead>
            <TableHead className="text-right">Tokens in / out</TableHead>
            <TableHead className="text-right">Cost</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((run) => (
            <TableRow key={run.id}>
              <TableCell>
                <Link
                  to="/w/$workspaceId/runs/$runId"
                  params={{ workspaceId, runId: run.id }}
                  className="font-medium hover:underline"
                  title={run.started_at}
                >
                  {formatRelative(run.started_at, now)}
                </Link>
              </TableCell>
              {showAgent && <TableCell>{names.get(run.agent_id) ?? "Unknown agent"}</TableCell>}
              <TableCell>
                <RunStatusBadge status={run.status} />
              </TableCell>
              <TableCell className="tabular text-right">
                {formatDuration(runDuration(run, now))}
              </TableCell>
              <TableCell className="tabular text-right">{run.model_calls}</TableCell>
              <TableCell className="tabular text-right">{run.tool_calls}</TableCell>
              <TableCell className="tabular text-right">
                {formatTokensCompact(run.tokens_in)} / {formatTokensCompact(run.tokens_out)}
              </TableCell>
              <TableCell className="tabular text-right">
                {formatMoney(run.cost_usd)}
                {run.unpriced_spans > 0 && <Unpriced count={run.unpriced_spans} />}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <LoadMore
        hasNextPage={runs.hasNextPage}
        isFetchingNextPage={runs.isFetchingNextPage}
        onLoadMore={() => void runs.fetchNextPage()}
      />
    </div>
  );
}
