import { useRun } from "@/api/queries/runs";
import { QueryError } from "@/components/common/query-error";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatDateTime } from "@/lib/format";

const STATUS: Record<string, string> = { ok: "OK", error: "Error", unset: "—" };

/** The run's tool calls with the looping input. */
export function LoopCalls({
  workspaceId,
  runId,
  fingerprint,
}: {
  workspaceId: string;
  runId: string;
  fingerprint: string;
}) {
  const run = useRun(workspaceId, runId);
  if (run.isPending) return <Skeleton className="h-32 w-full" />;
  if (run.isError) return <QueryError error={run.error} onRetry={() => void run.refetch()} />;
  const calls = run.data.spans.filter(
    (span) => span.kind === "tool" && span.tool_input_fp === fingerprint,
  );
  return (
    <section className="grid gap-3">
      <h2 className="text-base font-semibold">Repeated calls</h2>
      <Table aria-label="Repeated calls">
        <TableHeader>
          <TableRow>
            <TableHead>Time</TableHead>
            <TableHead>Tool</TableHead>
            <TableHead>Status</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {calls.map((span) => (
            <TableRow key={span.span_id}>
              <TableCell>{formatDateTime(span.start_time)}</TableCell>
              <TableCell>{span.tool_name ?? span.name}</TableCell>
              <TableCell>{STATUS[span.status] ?? span.status}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {run.data.spans_truncated && (
        <p className="text-sm text-muted-foreground">
          This run has more spans than the dashboard loads, so some calls may be missing.
        </p>
      )}
    </section>
  );
}
