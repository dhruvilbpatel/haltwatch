import { zodResolver } from "@hookform/resolvers/zod";
import { useRouter } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";
import { ApiError } from "@/api/client";
import { useArchiveWorkspace, useUpdateWorkspace } from "@/api/queries/workspaces";
import type { Workspace } from "@/api/types";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { FieldError } from "@/components/common/field-error";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";
import { errorMessage, showError } from "@/lib/errors";
import { timeZoneOptions } from "@/lib/time-zones";

const schema = z.object({
  name: z.string().trim().min(1, "Enter a name").max(100, "Use at most 100 characters"),
  time_zone: z.string().min(1),
});
type Values = z.infer<typeof schema>;

export function GeneralTab({ workspace }: { workspace: Workspace }) {
  const canWrite = workspace.role === "owner";
  const router = useRouter();
  const update = useUpdateWorkspace(workspace.id);
  const archive = useArchiveWorkspace(workspace.id);
  const [archiving, setArchiving] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);
  const zones = useMemo(() => timeZoneOptions(workspace.time_zone), [workspace.time_zone]);
  const form = useForm<Values>({
    resolver: zodResolver(schema),
    values: { name: workspace.name, time_zone: workspace.time_zone },
  });
  const { errors, isSubmitting, isDirty } = form.formState;

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    const changes: { name?: string; time_zone?: string } = {};
    if (values.name !== workspace.name) changes.name = values.name;
    if (values.time_zone !== workspace.time_zone) changes.time_zone = values.time_zone;
    if (Object.keys(changes).length === 0) return;
    try {
      await update.mutateAsync(changes);
      toast.success("Settings saved");
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) form.setError("name", { message: error.message });
      else setFormError(errorMessage(error));
    }
  });

  return (
    <div className="grid gap-6">
      <Card>
        <CardHeader>
          <CardTitle>General</CardTitle>
          <CardDescription>
            Cost days follow the workspace's time zone. Costs are shown in USD.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form className="grid max-w-md gap-4" onSubmit={onSubmit} noValidate>
            <div className="grid gap-2">
              <Label htmlFor="workspace-name">Name</Label>
              <Input id="workspace-name" disabled={!canWrite} {...form.register("name")} />
              <FieldError message={errors.name?.message} />
            </div>
            <div className="grid gap-2">
              <Label htmlFor="workspace-tz">Time zone</Label>
              <NativeSelect id="workspace-tz" disabled={!canWrite} {...form.register("time_zone")}>
                {zones.map((zone) => (
                  <option key={zone} value={zone}>
                    {zone}
                  </option>
                ))}
              </NativeSelect>
            </div>
            <FieldError message={formError ?? undefined} />
            {canWrite && (
              <div>
                <Button type="submit" disabled={isSubmitting || !isDirty}>
                  Save changes
                </Button>
              </div>
            )}
          </form>
        </CardContent>
      </Card>
      {canWrite && (
        <Card className="border-destructive/40">
          <CardHeader>
            <CardTitle>Danger zone</CardTitle>
            <CardDescription>
              Archiving hides the workspace from everyone. Its agents' API keys keep working until
              you revoke them.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <Button type="button" variant="destructive" onClick={() => setArchiving(true)}>
              Archive workspace
            </Button>
          </CardContent>
        </Card>
      )}
      <ConfirmDialog
        open={archiving}
        onOpenChange={setArchiving}
        title={`Archive ${workspace.name}?`}
        description="It disappears from the workspace list for everyone in your organization."
        confirmLabel="Archive"
        destructive
        confirmText={workspace.name}
        pending={archive.isPending}
        onConfirm={() =>
          archive.mutate(undefined, {
            onSuccess: () => {
              toast.success(`${workspace.name} archived`);
              setArchiving(false);
              router.history.replace("/");
            },
            onError: showError,
          })
        }
      />
    </div>
  );
}
