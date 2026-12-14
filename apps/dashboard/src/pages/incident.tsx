import { Link } from "@tanstack/react-router";
import { useId, useState } from "react";
import { toast } from "sonner";
import { ApiError } from "@/api/client";
import { useAgents } from "@/api/queries/agents";
import { useSendCommand } from "@/api/queries/commands";
import { useAcknowledgeIncident, useIncident, useResolveIncident } from "@/api/queries/incidents";
import { useWorkspace } from "@/api/queries/workspaces";
import { CommandDialog } from "@/components/agents/command-dialog";
import { NotFoundPage } from "@/components/common/not-found";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { DeliveryCard } from "@/components/incidents/delivery-card";
import { IncidentTimeline } from "@/components/incidents/incident-timeline";
import { STATUS_LABEL, TYPE_HELP, TYPE_LABEL } from "@/components/incidents/labels";
import { LoopCalls } from "@/components/incidents/loop-calls";
import { SeverityBadge } from "@/components/incidents/severity-badge";
import { ToldBadge } from "@/components/incidents/told-badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { showError } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";

function text(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function utcLabel(iso: string | null): string | null {
  if (iso === null || Number.isNaN(Date.parse(iso))) return null;
  return `${new Date(iso).toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

function ResumeAgentButton({ workspaceId, agentId }: { workspaceId: string; agentId: string }) {
  const send = useSendCommand(workspaceId, agentId);
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button type="button" onClick={() => setOpen(true)}>
        Resume agent
      </Button>
      <CommandDialog
        type={open ? "resume" : null}
        pending={send.isPending}
        onClose={() => setOpen(false)}
        onConfirm={(reason) =>
          send.mutate(
            { type: "resume", reason },
            {
              onSuccess: () => {
                toast.success("Resume sent");
                setOpen(false);
              },
              onError: showError,
            },
          )
        }
      />
    </>
  );
}

export function IncidentPage({ workspaceId, incidentId }: { workspaceId: string; incidentId: string }) {
  const detail = useIncident(workspaceId, incidentId);
  const workspace = useWorkspace(workspaceId);
  const agents = useAgents(workspaceId);
  const acknowledge = useAcknowledgeIncident(workspaceId);
  const resolve = useResolveIncident(workspaceId);
  const noteId = useId();
  const [resolving, setResolving] = useState(false);
  const [note, setNote] = useState("");

  if (detail.isPending) return <Skeleton className="h-96 w-full" />;
  if (detail.isError) {
    if (detail.error instanceof ApiError && detail.error.status === 404) {
      return <NotFoundPage title="Incident not found" />;
    }
    return <QueryError error={detail.error} onRetry={() => void detail.refetch()} />;
  }
  const { incident, details, events } = detail.data;
  const canWrite = workspace.data?.role === "owner";
  const rate = typeof details.rate_per_usd === "string" ? details.rate_per_usd : null;
  const currency = typeof details.currency === "string" ? details.currency : workspace.data?.currency;

  // The incident's own agent, or else the agents a workspace-wide incident paused or killed.
  const linkedAgents: { id: string; name: string }[] = incident.agent
    ? [incident.agent]
    : (Array.isArray(details.agent_ids) ? details.agent_ids : [])
        .filter((id): id is string => typeof id === "string")
        .map((id) => ({
          id,
          name: agents.data?.items.find((a) => a.id === id)?.name ?? "agent",
        }));

  const loopAgent =
    incident.type === "loop_detected" && incident.agent
      ? agents.data?.items.find(
          (a) =>
            a.id === incident.agent?.id &&
            a.status === "paused" &&
            a.status_cause === "loop" &&
            a.status_incident_id === incident.id,
        )
      : undefined;

  return (
    <div className="grid gap-6">
      <PageHeader
        title={incident.summary}
        description={
          <span className="flex flex-wrap items-center gap-1.5">
            <SeverityBadge severity={incident.severity} />
            <span>{TYPE_LABEL[incident.type]}</span>
            <span>· {STATUS_LABEL[incident.status]}</span>
          </span>
        }
        actions={
          canWrite && (
            <>
              {loopAgent && <ResumeAgentButton workspaceId={workspaceId} agentId={loopAgent.id} />}
              {incident.status === "open" && (
                <Button
                  type="button"
                  variant="outline"
                  disabled={acknowledge.isPending}
                  onClick={() =>
                    acknowledge.mutate(
                      { id: incident.id },
                      { onSuccess: () => toast.success("Acknowledged"), onError: showError },
                    )
                  }
                >
                  Acknowledge
                </Button>
              )}
              {incident.status !== "resolved" && (
                <Button type="button" onClick={() => setResolving(true)}>
                  Resolve
                </Button>
              )}
            </>
          )
        }
      />
      <Card>
        <CardHeader>
          <CardTitle>Details</CardTitle>
        </CardHeader>
        <CardContent className="grid gap-2 text-sm">
          <div>Opened {formatDateTime(incident.opened_at)}</div>
          <p className="text-muted-foreground">{TYPE_HELP[incident.type]}</p>
          {incident.type === "agent_dead" && text(details.last_seen_at) && (
            <div>Last check-in {formatDateTime(text(details.last_seen_at))}</div>
          )}
          {incident.type === "run_stuck" && text(details.last_activity_at) && (
            <div>Last activity {formatDateTime(text(details.last_activity_at))}</div>
          )}
          {incident.type === "schedule_missed" && utcLabel(text(details.due_at)) && (
            <div>
              Due {utcLabel(text(details.due_at))}
              {typeof details.grace_min === "number" ? `, ${details.grace_min} min grace` : ""}
            </div>
          )}
          {incident.type === "schedule_missed" &&
            typeof details.missed_count === "number" &&
            details.missed_count > 1 && <div>{details.missed_count} runs missed</div>}
          {incident.type === "loop_detected" && typeof details.threshold === "number" && (
            <div>Pauses after {details.threshold} identical calls</div>
          )}
          <div>
            {incident.notified_at ? (
              <>Told: Sent {formatDateTime(incident.notified_at)}</>
            ) : (
              <span className="inline-flex items-center gap-1">
                Told: <ToldBadge told={incident.told} />
              </span>
            )}
          </div>
          {incident.acknowledged_at && <div>Acknowledged {formatDateTime(incident.acknowledged_at)}</div>}
          {incident.resolved_at && (
            <div>
              Resolved {formatDateTime(incident.resolved_at)}
              {incident.resolution === "period_reset"
                ? " (the budget period ended)"
                : incident.resolution === "auto"
                  ? " (resolved on its own)"
                  : ""}
            </div>
          )}
          {rate && currency && (
            <div>
              Exchange rate used: 1 USD = {rate} {currency}
            </div>
          )}
          <div className="flex flex-wrap gap-3">
            {linkedAgents.map((agent) => (
              <Link
                key={agent.id}
                to="/w/$workspaceId/agents/$agentId"
                params={{ workspaceId, agentId: agent.id }}
                className="underline"
              >
                Go to {agent.name}
              </Link>
            ))}
            {incident.run_id && (
              <Link
                to="/w/$workspaceId/runs/$runId"
                params={{ workspaceId, runId: incident.run_id }}
                className="underline"
              >
                Open the run
              </Link>
            )}
            {detail.data.budget && (
              <Link to="/w/$workspaceId/budgets" params={{ workspaceId }} className="underline">
                Open budgets
              </Link>
            )}
          </div>
        </CardContent>
      </Card>
      <DeliveryCard deliveries={detail.data.deliveries} />
      {incident.type === "loop_detected" && incident.run_id && text(details.tool_input_fp) && (
        <LoopCalls
          workspaceId={workspaceId}
          runId={incident.run_id}
          fingerprint={text(details.tool_input_fp) as string}
        />
      )}
      <section className="grid gap-3">
        <h2 className="text-base font-semibold">What happened</h2>
        <IncidentTimeline events={events} />
      </section>
      <Dialog
        open={resolving}
        onOpenChange={(open) => {
          if (!open) {
            setResolving(false);
            setNote("");
          }
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Resolve this incident?</DialogTitle>
            <DialogDescription>Resolving doesn't resume a paused agent.</DialogDescription>
          </DialogHeader>
          <div className="grid gap-2">
            <Label htmlFor={noteId}>Note (optional)</Label>
            <Textarea id={noteId} maxLength={1000} value={note} onChange={(e) => setNote(e.target.value)} />
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setResolving(false)}>
              Cancel
            </Button>
            <Button
              type="button"
              disabled={resolve.isPending}
              onClick={() =>
                resolve.mutate(
                  { id: incident.id, note: note.trim() },
                  {
                    onSuccess: () => {
                      toast.success("Resolved");
                      setResolving(false);
                      setNote("");
                    },
                    onError: showError,
                  },
                )
              }
            >
              Resolve incident
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
