import { toast } from "sonner";
import { useUpdateAgent } from "@/api/queries/agents";
import type { Agent, FailureMode } from "@/api/types";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { showError } from "@/lib/errors";

const OPTIONS: { value: FailureMode; label: string; help: string }[] = [
  {
    value: "fail_open",
    label: "Fail open",
    help: "If Haltwatch can't be reached, keep running on the allowance already held.",
  },
  {
    value: "fail_closed",
    label: "Fail closed",
    help: "If Haltwatch can't be reached for 15 seconds, refuse model and tool calls.",
  },
];

export function FailureModeCard({
  workspaceId,
  agent,
  canWrite,
}: {
  workspaceId: string;
  agent: Agent;
  canWrite: boolean;
}) {
  const update = useUpdateAgent(workspaceId, agent.id);
  return (
    <Card>
      <CardHeader>
        <CardTitle>When Haltwatch is unreachable</CardTitle>
      </CardHeader>
      <CardContent>
        <fieldset className="grid gap-3" disabled={!canWrite || update.isPending}>
          <legend className="sr-only">Failure mode</legend>
          {OPTIONS.map((option) => (
            <label key={option.value} className="flex items-start gap-2 text-sm">
              <input
                type="radio"
                name={`failure-mode-${agent.id}`}
                value={option.value}
                checked={agent.failure_mode === option.value}
                onChange={() =>
                  update.mutate(
                    { failure_mode: option.value },
                    { onSuccess: () => toast.success("Failure mode saved"), onError: showError },
                  )
                }
                className="mt-1"
              />
              <span>
                <span className="font-medium">{option.label}</span>
                <span className="block text-muted-foreground">{option.help}</span>
              </span>
            </label>
          ))}
        </fieldset>
      </CardContent>
    </Card>
  );
}
