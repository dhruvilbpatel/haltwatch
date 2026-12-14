import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { toast } from "sonner";
import { ApiError } from "@/api/client";
import { useApproval, useApprove, useDeny } from "@/api/queries/approvals";
import { useWorkspace } from "@/api/queries/workspaces";
import { ApprovalStatusBadge, decidedBy } from "@/components/approvals/approval-status";
import { Countdown } from "@/components/approvals/countdown";
import { DenyDialog } from "@/components/approvals/deny-dialog";
import { NotFoundPage } from "@/components/common/not-found";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { DeliveryCard } from "@/components/incidents/delivery-card";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { showError } from "@/lib/errors";
import { formatDateTime, formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

const STALE_MS = 60_000;

function show(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

export function ApprovalPage({ workspaceId, approvalId }: { workspaceId: string; approvalId: string }) {
  const detail = useApproval(workspaceId, approvalId);
  const workspace = useWorkspace(workspaceId);
  const approve = useApprove(workspaceId);
  const deny = useDeny(workspaceId);
  const now = useNow();
  const [denying, setDenying] = useState(false);
  const [conflict, setConflict] = useState<string | null>(null);

  if (detail.isPending) return <Skeleton className="h-96 w-full" />;
  if (detail.isError) {
    if (detail.error instanceof ApiError && detail.error.status === 404) {
      return <NotFoundPage title="Approval request not found" />;
    }
    return <QueryError error={detail.error} onRetry={() => void detail.refetch()} />;
  }
  const d = detail.data;
  const a = d.approval;
  const pending = a.status === "pending";
  const canWrite = workspace.data?.role === "owner";
  const seen = d.waiting_seen_at ? new Date(d.waiting_seen_at).getTime() : null;
  const stale = pending && seen !== null && now - seen > STALE_MS;

  const act = async (fn: () => Promise<unknown>, done: string) => {
    setConflict(null);
    try {
      await fn();
      toast.success(done);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) setConflict(error.message);
      else showError(error);
    }
  };

  return (
    <div className="grid gap-6">
      <PageHeader
        title={<span className="font-mono">{a.tool_name}</span>}
        description={
          <span className="flex flex-wrap items-center gap-2">
            <ApprovalStatusBadge status={a.status} />
            {pending ? <Countdown expiresAt={a.expires_at} /> : <span>{decidedBy(a)}</span>}
          </span>
        }
      />
      {conflict && (
        <Alert>
          <AlertDescription>{conflict}</AlertDescription>
        </Alert>
      )}
      {pending && canWrite && (
        <div className="flex gap-2">
          <Button onClick={() => void act(() => approve.mutateAsync({ id: a.id }), "Approved")}>Approve</Button>
          <Button variant="outline" onClick={() => setDenying(true)}>
            Deny
          </Button>
        </div>
      )}
      <div className="grid gap-6 lg:grid-cols-2">
        <Card>
          <CardHeader>
            <CardTitle>Arguments</CardTitle>
          </CardHeader>
          <CardContent>
            {d.preview === null ? (
              <p className="text-sm text-muted-foreground">Arguments removed after 30 days</p>
            ) : Object.keys(d.preview).length === 0 ? (
              <p className="text-sm text-muted-foreground">No arguments shared</p>
            ) : (
              <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-2 text-sm">
                {Object.entries(d.preview).map(([key, value]) => (
                  <div key={key} className="contents">
                    <dt className="font-mono text-muted-foreground">{key}</dt>
                    <dd className="min-w-0 break-words font-mono">{show(value)}</dd>
                  </div>
                ))}
              </dl>
            )}
          </CardContent>
        </Card>
        <Card>
          <CardHeader>
            <CardTitle>Details</CardTitle>
          </CardHeader>
          <CardContent>
            <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-2 text-sm">
              <dt className="text-muted-foreground">Agent</dt>
              <dd>
                <Link to="/w/$workspaceId/agents/$agentId" params={{ workspaceId, agentId: a.agent.id }}>
                  {a.agent.name}
                </Link>
              </dd>
              <dt className="text-muted-foreground">Run</dt>
              <dd>
                {a.run_id ? (
                  <Link to="/w/$workspaceId/runs/$runId" params={{ workspaceId, runId: a.run_id }}>
                    Open the run
                  </Link>
                ) : (
                  <span className="font-mono">{d.trace_id ?? "—"}</span>
                )}
              </dd>
              <dt className="text-muted-foreground">Rule</dt>
              <dd>
                <span className="font-mono">{d.rule_pattern}</span>, {Math.round(d.timeout_s / 60)} min timeout
              </dd>
              <dt className="text-muted-foreground">Requested</dt>
              <dd>{formatDateTime(a.requested_at)}</dd>
              {pending && seen !== null && (
                <>
                  <dt className="text-muted-foreground">Last check</dt>
                  <dd>
                    {stale
                      ? `The agent stopped checking ${formatRelative(d.waiting_seen_at, now)}`
                      : `Agent last checked ${formatRelative(d.waiting_seen_at, now)}`}
                  </dd>
                </>
              )}
              {a.reason && (
                <>
                  <dt className="text-muted-foreground">Told the agent</dt>
                  <dd>{a.reason}</dd>
                </>
              )}
            </dl>
          </CardContent>
        </Card>
      </div>
      <DeliveryCard deliveries={d.deliveries} emptyText="No messages for this request." />
      <DenyDialog
        key={denying ? "open" : "closed"}
        open={denying}
        onOpenChange={setDenying}
        pending={deny.isPending}
        onDeny={(reason) => {
          setDenying(false);
          void act(() => deny.mutateAsync({ id: a.id, reason }), "Denied");
        }}
      />
    </div>
  );
}
