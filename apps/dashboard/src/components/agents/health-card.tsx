import { useId, useState } from "react";
import { toast } from "sonner";
import { type HealthChanges, useCronPreview, useUpdateAgentHealth } from "@/api/queries/agents";
import type { Agent, Lifecycle } from "@/api/types";
import { FieldError } from "@/components/common/field-error";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { fieldErrors, showError } from "@/lib/errors";

interface Defaults {
  dead_after_s: number;
  stuck_after_min: number;
  loop_threshold: number;
}

const LIFECYCLES: { value: Lifecycle; label: string; help: string }[] = [
  {
    value: "short_lived",
    label: "Short-lived",
    help: "Runs and exits. Haltwatch doesn't expect it to keep checking in.",
  },
  {
    value: "always_on",
    label: "Always on",
    help: "Should keep running. Haltwatch flags it dead when its check-ins stop.",
  },
  {
    value: "scheduled",
    label: "Scheduled",
    help: "Runs on a schedule. Haltwatch flags a run that doesn't start on time.",
  },
];
const WHOLE = /^\d+$/;
const NUMBER_MESSAGE = "Enter a whole number";

function field(value: number | null): string {
  return value === null ? "" : String(value);
}

function utcLabel(iso: string): string {
  return `${new Date(iso).toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

function UseDefault({ label, onClick }: { label: string; onClick: () => void }) {
  return (
    <Button type="button" variant="ghost" aria-label={`Use default ${label}`} onClick={onClick}>
      Use default
    </Button>
  );
}

export function HealthCard({
  workspaceId,
  agent,
  defaults,
  canWrite,
}: {
  workspaceId: string;
  agent: Agent;
  defaults: Defaults;
  canWrite: boolean;
}) {
  const update = useUpdateAgentHealth(workspaceId, agent.id);
  const settings = agent.health_settings;
  const ids = { dead: useId(), stuck: useId(), loop: useId(), schedule: useId(), grace: useId() };
  const [lifecycle, setLifecycle] = useState<Lifecycle>(agent.lifecycle);
  const [deadAfter, setDeadAfter] = useState(field(settings.overrides.dead_after_s));
  const [stuckAfter, setStuckAfter] = useState(field(settings.overrides.stuck_after_min));
  const [loopOn, setLoopOn] = useState(settings.loop_threshold !== 0);
  const [loopThreshold, setLoopThreshold] = useState(
    settings.overrides.loop_threshold ? String(settings.overrides.loop_threshold) : "",
  );
  const [schedule, setSchedule] = useState(settings.schedule ?? "");
  const [grace, setGrace] = useState(String(settings.schedule_grace_min));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const preview = useCronPreview(workspaceId, lifecycle === "scheduled" ? schedule : "");
  const previewError = preview.error ? fieldErrors(preview.error).schedule : undefined;

  const save = () => {
    const found: Record<string, string> = {};
    const whole = (name: string, value: string, optional: boolean): number | null => {
      const trimmed = value.trim();
      if (trimmed === "" && optional) return null;
      if (!WHOLE.test(trimmed)) {
        found[name] = NUMBER_MESSAGE;
        return null;
      }
      return Number(trimmed);
    };
    const dead = whole("dead_after_s", deadAfter, true);
    const stuck = whole("stuck_after_min", stuckAfter, true);
    const loop = loopOn ? whole("loop_threshold", loopThreshold, true) : 0;
    const graceMin = whole("schedule_grace_min", grace, false);
    if (Object.keys(found).length > 0) {
      setErrors(found);
      return;
    }
    const changes: HealthChanges = {};
    if (lifecycle !== agent.lifecycle) changes.lifecycle = lifecycle;
    if (dead !== settings.overrides.dead_after_s) changes.dead_after_s = dead;
    if (stuck !== settings.overrides.stuck_after_min) changes.stuck_after_min = stuck;
    if (loop !== settings.overrides.loop_threshold) changes.loop_threshold = loop;
    const cleaned = schedule.trim() === "" ? null : schedule.trim();
    if (cleaned !== settings.schedule) changes.schedule = cleaned;
    if (graceMin !== null && graceMin !== settings.schedule_grace_min) {
      changes.schedule_grace_min = graceMin;
    }
    if (Object.keys(changes).length === 0) {
      toast.info("Nothing to change");
      return;
    }
    update.mutate(changes, {
      onSuccess: () => {
        setErrors({});
        toast.success("Health settings saved");
      },
      onError: (error) => {
        // Only fields on screen can show their error; anything else goes to a toast.
        const shown = new Set(["stuck_after_min"]);
        if (lifecycle === "always_on") shown.add("dead_after_s");
        if (lifecycle === "scheduled") shown.add("schedule").add("schedule_grace_min");
        if (loopOn) shown.add("loop_threshold");
        const fields = fieldErrors(error);
        if (Object.keys(fields).some((name) => shown.has(name))) setErrors(fields);
        else showError(error);
      },
    });
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>Health checks</CardTitle>
        <CardDescription>
          How Haltwatch decides this agent is dead, stuck or looping. Empty fields use the workspace
          default.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <fieldset className="grid gap-4" disabled={!canWrite || update.isPending}>
          <legend className="sr-only">Health checks</legend>
          <div className="grid gap-2" role="radiogroup" aria-label="How this agent runs">
            {LIFECYCLES.map((option) => (
              <label key={option.value} className="flex items-start gap-2 text-sm">
                <input
                  type="radio"
                  name={`lifecycle-${agent.id}`}
                  value={option.value}
                  checked={lifecycle === option.value}
                  onChange={() => setLifecycle(option.value)}
                  className="mt-1"
                />
                <span>
                  <span className="font-medium">{option.label}</span>
                  <span className="block text-muted-foreground">{option.help}</span>
                </span>
              </label>
            ))}
          </div>

          {lifecycle === "always_on" && (
            <div className="grid gap-2">
              <Label htmlFor={ids.dead}>Mark dead after (seconds)</Label>
              <div className="flex gap-2">
                <Input
                  id={ids.dead}
                  inputMode="numeric"
                  placeholder={`Workspace default (${defaults.dead_after_s})`}
                  value={deadAfter}
                  onChange={(e) => setDeadAfter(e.target.value)}
                />
                {canWrite && deadAfter !== "" && (
                  <UseDefault label="dead after" onClick={() => setDeadAfter("")} />
                )}
              </div>
              <FieldError message={errors.dead_after_s} />
            </div>
          )}

          {lifecycle === "scheduled" && (
            <>
              {!settings.schedule_valid && schedule === settings.schedule && (
                <p className="text-sm text-destructive">
                  This schedule can't be read. Enter it again.
                </p>
              )}
              <div className="grid gap-2">
                <Label htmlFor={ids.schedule}>Schedule (cron, UTC)</Label>
                <Input
                  id={ids.schedule}
                  autoComplete="off"
                  placeholder="0 * * * *"
                  value={schedule}
                  onChange={(e) => setSchedule(e.target.value)}
                />
                <FieldError message={errors.schedule ?? previewError} />
                {preview.data && !previewError && (
                  <div className="text-sm text-muted-foreground">
                    Next runs:
                    <ul className="ml-4 list-disc">
                      {preview.data.next_runs.map((iso) => (
                        <li key={iso}>{utcLabel(iso)}</li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
              <div className="grid gap-2">
                <Label htmlFor={ids.grace}>Grace period (minutes)</Label>
                <Input
                  id={ids.grace}
                  inputMode="numeric"
                  value={grace}
                  onChange={(e) => setGrace(e.target.value)}
                />
                <FieldError message={errors.schedule_grace_min} />
              </div>
            </>
          )}

          <div className="grid gap-2">
            <Label htmlFor={ids.stuck}>Stuck after (minutes)</Label>
            <div className="flex gap-2">
              <Input
                id={ids.stuck}
                inputMode="numeric"
                placeholder={`Workspace default (${defaults.stuck_after_min})`}
                value={stuckAfter}
                onChange={(e) => setStuckAfter(e.target.value)}
              />
              {canWrite && stuckAfter !== "" && (
                <UseDefault label="stuck after" onClick={() => setStuckAfter("")} />
              )}
            </div>
            <FieldError message={errors.stuck_after_min} />
          </div>

          <div className="grid gap-2">
            <label className="flex items-center gap-2 text-sm font-medium">
              <input
                type="checkbox"
                checked={loopOn}
                onChange={(e) => setLoopOn(e.target.checked)}
              />
              Detect loops
            </label>
            {loopOn && (
              <>
                <Label htmlFor={ids.loop}>Identical calls before pausing</Label>
                <div className="flex gap-2">
                  <Input
                    id={ids.loop}
                    inputMode="numeric"
                    placeholder={`Workspace default (${defaults.loop_threshold})`}
                    value={loopThreshold}
                    onChange={(e) => setLoopThreshold(e.target.value)}
                  />
                  {canWrite && loopThreshold !== "" && (
                    <UseDefault label="loop threshold" onClick={() => setLoopThreshold("")} />
                  )}
                </div>
                <FieldError message={errors.loop_threshold} />
              </>
            )}
          </div>

          {canWrite && (
            <div>
              <Button type="button" onClick={save} disabled={update.isPending}>
                Save health settings
              </Button>
            </div>
          )}
        </fieldset>
      </CardContent>
    </Card>
  );
}
