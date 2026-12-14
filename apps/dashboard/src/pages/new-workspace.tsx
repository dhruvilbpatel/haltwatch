import { zodResolver } from "@hookform/resolvers/zod";
import { useRouter } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";
import { ApiError } from "@/api/client";
import { useCreateWorkspace } from "@/api/queries/workspaces";
import { FieldError } from "@/components/common/field-error";
import { PageHeader } from "@/components/common/page-header";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";
import { errorMessage } from "@/lib/errors";
import { browserTimeZone, timeZoneOptions } from "@/lib/time-zones";

const schema = z.object({
  name: z.string().trim().min(1, "Enter a name").max(100, "Use at most 100 characters"),
  time_zone: z.string().min(1),
});
type Values = z.infer<typeof schema>;

export function NewWorkspacePage() {
  const router = useRouter();
  const create = useCreateWorkspace();
  const initialZone = useMemo(() => browserTimeZone(), []);
  const zones = useMemo(() => timeZoneOptions(initialZone), [initialZone]);
  const [formError, setFormError] = useState<string | null>(null);
  const form = useForm<Values>({
    resolver: zodResolver(schema),
    defaultValues: { name: "", time_zone: initialZone },
  });

  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    try {
      const workspace = await create.mutateAsync(values);
      toast.success(`${workspace.name} created`);
      router.history.push(`/w/${workspace.id}/agents`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) form.setError("name", { message: error.message });
      else setFormError(errorMessage(error));
    }
  });

  return (
    <div className="grid max-w-md gap-6">
      <PageHeader
        title="New workspace"
        description="A workspace holds agents, API keys and costs, for a team or a client."
      />
      <form className="grid gap-4" onSubmit={onSubmit} noValidate>
        <div className="grid gap-2">
          <Label htmlFor="new-workspace-name">Name</Label>
          <Input id="new-workspace-name" autoFocus {...form.register("name")} />
          <FieldError message={form.formState.errors.name?.message} />
        </div>
        <div className="grid gap-2">
          <Label htmlFor="new-workspace-tz">Time zone</Label>
          <NativeSelect id="new-workspace-tz" {...form.register("time_zone")}>
            {zones.map((zone) => (
              <option key={zone} value={zone}>
                {zone}
              </option>
            ))}
          </NativeSelect>
        </div>
        <FieldError message={formError ?? undefined} />
        <div>
          <Button type="submit" disabled={form.formState.isSubmitting}>
            Create workspace
          </Button>
        </div>
      </form>
    </div>
  );
}
