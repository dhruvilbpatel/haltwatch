import { useCommands } from "@/api/queries/commands";
import type { CommandType } from "@/api/types";
import { LoadMore } from "@/components/common/load-more";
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
import { formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

const LABEL: Record<CommandType, string> = { pause: "Pause", resume: "Resume", kill: "Kill" };

export function CommandHistory({ workspaceId, agentId }: { workspaceId: string; agentId: string }) {
  const commands = useCommands(workspaceId, agentId);
  const now = useNow();
  if (commands.isPending) return <Skeleton className="h-32 w-full" />;
  if (commands.isError) {
    return <QueryError error={commands.error} onRetry={() => void commands.refetch()} />;
  }
  const items = commands.data.pages.flatMap((p) => p.items);
  if (items.length === 0) {
    return <p className="text-sm text-muted-foreground">No pause, resume or kill commands yet.</p>;
  }
  return (
    <div className="grid gap-2">
      <Table aria-label="Command history">
        <TableHeader>
          <TableRow>
            <TableHead>When</TableHead>
            <TableHead>Command</TableHead>
            <TableHead>By</TableHead>
            <TableHead>Reason</TableHead>
            <TableHead>Agent confirmed</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((c) => (
            <TableRow key={c.id}>
              <TableCell title={c.issued_at}>{formatRelative(c.issued_at, now)}</TableCell>
              <TableCell>{LABEL[c.type]}</TableCell>
              <TableCell>{c.source === "system" ? "Haltwatch" : (c.issued_by_email ?? "—")}
                {c.source === "telegram" ? " · Telegram" : ""}</TableCell>
              <TableCell className="max-w-80 truncate">{c.reason ?? "—"}</TableCell>
              <TableCell>
                {c.acknowledged_at ? formatRelative(c.acknowledged_at, now) : "Waiting"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <LoadMore
        hasNextPage={commands.hasNextPage}
        isFetchingNextPage={commands.isFetchingNextPage}
        onLoadMore={() => void commands.fetchNextPage()}
      />
    </div>
  );
}
