import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { toast } from "sonner";
import { useApprovals, useApprove, useDeny } from "@/api/queries/approvals";
import { useWorkspace } from "@/api/queries/workspaces";
import type { Approval } from "@/api/types";
import { ApprovalStatusBadge, decidedBy } from "@/components/approvals/approval-status";
import { Countdown } from "@/components/approvals/countdown";
import { DenyDialog } from "@/components/approvals/deny-dialog";
import { EmptyState } from "@/components/common/empty-state";
import { LoadMore } from "@/components/common/load-more";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { showError } from "@/lib/errors";
import { formatDateTime, formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

export type ApprovalsTab = "pending" | "history";

export function ApprovalsPage({
  workspaceId,
  tab,
  agentId,
  onTabChange,
}: {
  workspaceId: string;
  tab: ApprovalsTab;
  agentId?: string;
  onTabChange: (tab: ApprovalsTab) => void;
}) {
  const workspace = useWorkspace(workspaceId);
  const rows = useApprovals(workspaceId, { tab, agentId });
  const approve = useApprove(workspaceId);
  const deny = useDeny(workspaceId);
  const now = useNow();
  const [denying, setDenying] = useState<Approval | null>(null);
  const canWrite = workspace.data?.role === "owner";
  const items = rows.data?.pages.flatMap((p) => p.items) ?? [];

  const decide = async (fn: () => Promise<unknown>, done: string) => {
    try {
      await fn();
      toast.success(done);
    } catch (error) {
      showError(error);
    }
  };

  return (
    <div className="grid gap-6">
      <PageHeader title="Approvals" description="Tool calls that waited for a person, and what was decided." />
      <Tabs value={tab} onValueChange={(v) => onTabChange(v as ApprovalsTab)}>
        <TabsList>
          <TabsTrigger value="pending">Pending</TabsTrigger>
          <TabsTrigger value="history">History</TabsTrigger>
        </TabsList>
      </Tabs>
      {agentId && (
        <p className="text-sm text-muted-foreground">
          Filtered to one agent.{" "}
          <Link
            to="/w/$workspaceId/approvals"
            params={{ workspaceId }}
            search={{ tab }}
            className="underline underline-offset-4"
          >
            Show all agents
          </Link>
        </p>
      )}
      {rows.isPending ? (
        <Skeleton className="h-64 w-full" />
      ) : rows.isError ? (
        <QueryError error={rows.error} onRetry={() => void rows.refetch()} />
      ) : items.length === 0 ? (
        <EmptyState
          title={
            tab === "pending"
              ? agentId
                ? "No tool calls from this agent are waiting."
                : "No tool calls are waiting."
              : agentId
                ? "No approvals for this agent yet."
                : "No approvals yet."
          }
        >
          <p>Add a rule with Needs approval on an agent's page to ask before a tool runs.</p>
        </EmptyState>
      ) : (
        <Table aria-label={tab === "pending" ? "Pending approvals" : "Approval history"}>
          <TableHeader>
            <TableRow>
              <TableHead>Tool</TableHead>
              <TableHead>Agent</TableHead>
              <TableHead>Arguments</TableHead>
              <TableHead>{tab === "pending" ? "Requested" : "Outcome"}</TableHead>
              <TableHead>{tab === "pending" ? "Time left" : "Decided"}</TableHead>
              {tab === "pending" && canWrite && <TableHead className="sr-only">Decide</TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {items.map((a) => (
              <TableRow key={a.id}>
                <TableCell className="font-mono">
                  <Link to="/w/$workspaceId/approvals/$approvalId" params={{ workspaceId, approvalId: a.id }}>
                    {a.tool_name}
                  </Link>
                </TableCell>
                <TableCell>
                  <Link to="/w/$workspaceId/agents/$agentId" params={{ workspaceId, agentId: a.agent.id }}>
                    {a.agent.name}
                  </Link>
                </TableCell>
                <TableCell className="max-w-64 truncate" title={a.summary}>
                  {a.summary || "—"}
                </TableCell>
                {tab === "pending" ? (
                  <>
                    <TableCell>{formatRelative(a.requested_at, now)}</TableCell>
                    <TableCell>
                      <Countdown expiresAt={a.expires_at} />
                    </TableCell>
                    {canWrite && (
                      <TableCell className="text-right">
                        <Button size="sm" onClick={() => void decide(() => approve.mutateAsync({ id: a.id }), "Approved")}>
                          Approve
                        </Button>{" "}
                        <Button size="sm" variant="outline" onClick={() => setDenying(a)}>
                          Deny
                        </Button>
                      </TableCell>
                    )}
                  </>
                ) : (
                  <>
                    <TableCell>
                      <ApprovalStatusBadge status={a.status} />
                    </TableCell>
                    <TableCell>
                      <div>{decidedBy(a)}</div>
                      <div className="text-xs text-muted-foreground">
                        {a.decided_at ? formatDateTime(a.decided_at) : "—"}
                      </div>
                    </TableCell>
                  </>
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      <LoadMore
        hasNextPage={rows.hasNextPage}
        isFetchingNextPage={rows.isFetchingNextPage}
        onLoadMore={() => void rows.fetchNextPage()}
      />
      <DenyDialog
        key={denying?.id ?? "none"}
        open={denying !== null}
        onOpenChange={(open) => !open && setDenying(null)}
        pending={deny.isPending}
        onDeny={(reason) => {
          const target = denying;
          setDenying(null);
          if (target) void decide(() => deny.mutateAsync({ id: target.id, reason }), "Denied");
        }}
      />
    </div>
  );
}
