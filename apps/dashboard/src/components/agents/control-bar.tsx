import { Link } from "@tanstack/react-router";
import { EyeIcon } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { useBudgets } from "@/api/queries/budgets";
import { useCommands, useSendCommand } from "@/api/queries/commands";
import type { Agent, Budget, CommandType } from "@/api/types";
import { CommandDialog } from "@/components/agents/command-dialog";
import { PERIOD_LABEL } from "@/components/budgets/budget-dialog";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { showError } from "@/lib/errors";
import { formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

const SENT: Record<CommandType, string> = {
  pause: "Pause sent. The agent waits at its next model or tool call.",
  resume: "Resume sent.",
  kill: "Kill sent. The agent stops at its next model or tool call.",
};

/** The page header shows the one status badge; this bar shows confirmation and the buttons. */
export function ControlBar({
  workspaceId,
  agent,
  canWrite,
}: {
  workspaceId: string;
  agent: Agent;
  canWrite: boolean;
}) {
  const send = useSendCommand(workspaceId, agent.id);
  const budgets = useBudgets(workspaceId);
  const commands = useCommands(workspaceId, agent.id);
  const now = useNow();
  const [dialog, setDialog] = useState<CommandType | null>(null);

  if (agent.connection !== "sdk") {
    return (
      <Alert>
        <EyeIcon />
        <AlertTitle>Watch only</AlertTitle>
        <AlertDescription>
          This agent connects through OpenTelemetry only, so Haltwatch shows what it does but
          can't pause, resume or kill it.
        </AlertDescription>
      </Alert>
    );
  }
  const latest = commands.data?.pages[0]?.items[0];
  const confirmation = agent.pending_command
    ? "Waiting for the agent to confirm"
    : latest?.acknowledged_at
      ? `Confirmed by the agent ${formatRelative(latest.acknowledged_at, now)}`
      : null;
  // A lease is refused once spent + reserved reaches the limit (policy/leases.py), while
  // state counts settled spend only, so a budget held up by open leases is exhausted too.
  const isExhausted = (b: Budget) =>
    b.state === "exhausted" ||
    (b.spent !== null && b.reserved !== null && Number(b.spent) + Number(b.reserved) >= Number(b.limit));
  const exhausted = (budgets.data ?? []).filter(
    (b) => isExhausted(b) && (b.scope.kind === "workspace" || b.scope.agent_id === agent.id),
  );
  const first = exhausted[0];
  const warning =
    dialog === "resume" && first
      ? `The ${PERIOD_LABEL[first.period].toLowerCase()} budget is still exhausted, so the agent will be paused again at its next model call. Raise the budget first.`
      : undefined;
  const controllable = agent.status !== "archived";
  const showControls = canWrite && controllable;

  return (
    <div className="flex flex-wrap items-center gap-3 rounded-lg border p-3">
      <span className="text-sm font-medium">
        {agent.status === "active"
          ? "Running normally"
          : agent.status === "paused" && agent.status_cause === "loop"
            ? "Paused: loop detected"
            : "Not taking new calls"}
      </span>
      {agent.status === "paused" && agent.status_cause === "loop" && agent.status_incident_id && (
        <Link
          to="/w/$workspaceId/incidents/$incidentId"
          params={{ workspaceId, incidentId: agent.status_incident_id }}
          className="text-sm underline"
        >
          See the incident
        </Link>
      )}
      {confirmation && agent.status !== "active" && (
        <span className="text-sm text-muted-foreground">{confirmation}</span>
      )}
      {showControls && (
        <span className="ml-auto flex gap-2">
          {agent.status === "active" && (
            <Button type="button" variant="outline" onClick={() => setDialog("pause")}>
              Pause
            </Button>
          )}
          {agent.status !== "active" && (
            <Button
              type="button"
              onClick={() => {
                setDialog("resume");
                // The warning below must reflect spend right now, not when the page loaded.
                void budgets.refetch();
              }}
            >
              Resume
            </Button>
          )}
          {agent.status !== "killed" && (
            <Button type="button" variant="destructive" onClick={() => setDialog("kill")}>
              Kill
            </Button>
          )}
        </span>
      )}
      <CommandDialog
        type={dialog}
        warning={warning}
        pending={send.isPending}
        onClose={() => setDialog(null)}
        onConfirm={(reason) => {
          if (!dialog) return;
          const type = dialog;
          send.mutate(
            { type, reason },
            {
              onSuccess: (result) => {
                toast.success(result.changed ? SENT[type] : "Nothing to change");
                setDialog(null);
              },
              onError: showError,
            },
          );
        }}
      />
    </div>
  );
}
