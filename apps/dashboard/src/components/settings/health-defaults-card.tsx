import { useId, useState } from "react";
import { toast } from "sonner";
import { useUpdateWorkspace, type WorkspaceChanges } from "@/api/queries/workspaces";
import type { Workspace } from "@/api/types";
import { FieldError } from "@/components/common/field-error";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { fieldErrors, showError } from "@/lib/errors";

type Key = "dead_after_s" | "stuck_after_min" | "loop_threshold";
const FIELDS: { key: Key; label: string; min: number; max: number }[] = [
  { key: "dead_after_s", label: "Mark always-on agents dead after (seconds)", min: 30, max: 86400 },
  { key: "stuck_after_min", label: "Stuck after (minutes)", min: 1, max: 1440 },
  { key: "loop_threshold", label: "Identical calls before pausing", min: 2, max: 100 },
];

export function HealthDefaultsCard({ workspace }: { workspace: Workspace }) {
  const update = useUpdateWorkspace(workspace.id);
  const canWrite = workspace.role === "owner";
  const baseId = useId();
  const [values, setValues] = useState<Record<Key, string>>({
    dead_after_s: String(workspace.dead_after_s),
    stuck_after_min: String(workspace.stuck_after_min),
    loop_threshold: String(workspace.loop_threshold),
  });
  const [errors, setErrors] = useState<Record<string, string>>({});

  const save = () => {
    const found: Record<string, string> = {};
    const changes: WorkspaceChanges = {};
    for (const { key, min, max } of FIELDS) {
      const text = values[key].trim();
      const value = Number(text);
      if (!/^\d+$/.test(text) || value < min || value > max) {
        found[key] = `Enter ${min} to ${max}`;
      } else if (value !== workspace[key]) {
        changes[key] = value;
      }
    }
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    if (Object.keys(changes).length === 0) {
      toast.info("Nothing to change");
      return;
    }
    update.mutate(changes, {
      onSuccess: () => {
        setErrors({});
        toast.success("Health defaults saved");
      },
      onError: (error) => {
        const fields = fieldErrors(error);
        if (FIELDS.some(({ key }) => key in fields)) setErrors(fields);
        else showError(error);
      },
    });
  };

  return (
    <Card>
      <CardHeader>
        <CardTitle>Health defaults</CardTitle>
        <CardDescription>
          Used by every agent that doesn't set its own value on its page.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <fieldset className="grid gap-4" disabled={!canWrite || update.isPending}>
          <legend className="sr-only">Health defaults</legend>
          {FIELDS.map(({ key, label }) => (
            <div key={key} className="grid gap-2">
              <Label htmlFor={`${baseId}-${key}`}>{label}</Label>
              <Input
                id={`${baseId}-${key}`}
                inputMode="numeric"
                value={values[key]}
                onChange={(e) => setValues((v) => ({ ...v, [key]: e.target.value }))}
              />
              <FieldError message={errors[key]} />
            </div>
          ))}
          {canWrite && (
            <div>
              <Button type="button" onClick={save}>
                Save health defaults
              </Button>
            </div>
          )}
        </fieldset>
      </CardContent>
    </Card>
  );
}
