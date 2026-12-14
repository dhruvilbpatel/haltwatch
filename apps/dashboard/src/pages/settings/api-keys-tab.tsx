import { zodResolver } from "@hookform/resolvers/zod";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";
import { useApiKeys, useCreateApiKey, useRevokeApiKey } from "@/api/queries/api-keys";
import type { ApiKey } from "@/api/types";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { FieldError } from "@/components/common/field-error";
import { QueryError } from "@/components/common/query-error";
import { SdkSnippet } from "@/components/common/sdk-snippet";
import { SecretOnceDialog } from "@/components/common/secret-once-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { errorMessage, showError } from "@/lib/errors";
import { formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

const schema = z.object({ name: z.string().trim().min(1, "Name the key").max(100) });
type Values = z.infer<typeof schema>;

export function ApiKeysTab({ workspaceId, canWrite }: { workspaceId: string; canWrite: boolean }) {
  const list = useApiKeys(workspaceId);
  const create = useCreateApiKey(workspaceId);
  const revoke = useRevokeApiKey(workspaceId);
  const now = useNow();
  const [creating, setCreating] = useState(false);
  const [secret, setSecret] = useState<string | null>(null);
  const [revoking, setRevoking] = useState<ApiKey | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const form = useForm<Values>({ resolver: zodResolver(schema), defaultValues: { name: "" } });

  const onCreate = form.handleSubmit(async ({ name }) => {
    setFormError(null);
    try {
      const created = await create.mutateAsync(name);
      setCreating(false);
      form.reset();
      setSecret(created.key);
    } catch (error) {
      setFormError(errorMessage(error));
    }
  });

  return (
    <div className="grid gap-4">
      <div className="flex items-center justify-between gap-4">
        <p className="text-sm text-muted-foreground">
          Agents use an API key to send telemetry to this workspace.
        </p>
        {canWrite && (
          <Button type="button" onClick={() => setCreating(true)}>
            Create API key
          </Button>
        )}
      </div>
      {list.isPending ? (
        <Skeleton className="h-32 w-full" />
      ) : list.isError ? (
        <QueryError error={list.error} onRetry={() => void list.refetch()} />
      ) : list.data.length === 0 ? (
        <p className="text-sm text-muted-foreground">No API keys yet.</p>
      ) : (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>Name</TableHead>
              <TableHead>Key</TableHead>
              <TableHead>Created</TableHead>
              <TableHead>Last used</TableHead>
              <TableHead>Status</TableHead>
              {canWrite && <TableHead className="sr-only">Actions</TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {list.data.map((key) => (
              <TableRow key={key.id}>
                <TableCell className="font-medium">{key.name}</TableCell>
                <TableCell>
                  <code className="font-mono text-xs">hwk_{key.prefix}_…</code>
                </TableCell>
                <TableCell>{formatRelative(key.created_at, now)}</TableCell>
                <TableCell>{formatRelative(key.last_used_at, now)}</TableCell>
                <TableCell>
                  {key.revoked_at ? (
                    <Badge variant="outline">Revoked</Badge>
                  ) : (
                    <Badge variant="secondary">Active</Badge>
                  )}
                </TableCell>
                {canWrite && (
                  <TableCell className="text-right">
                    {!key.revoked_at && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        aria-label={`Revoke ${key.name}`}
                        onClick={() => setRevoking(key)}
                      >
                        Revoke
                      </Button>
                    )}
                  </TableCell>
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}

      <Dialog open={creating} onOpenChange={setCreating}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Create an API key</DialogTitle>
            <DialogDescription>Name it after where it's used, such as "production".</DialogDescription>
          </DialogHeader>
          <form className="grid gap-4" onSubmit={onCreate} noValidate>
            <div className="grid gap-2">
              <Label htmlFor="key-name">Key name</Label>
              <Input id="key-name" autoComplete="off" {...form.register("name")} />
              <FieldError message={form.formState.errors.name?.message} />
            </div>
            <FieldError message={formError ?? undefined} />
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setCreating(false)}>
                Cancel
              </Button>
              <Button type="submit" disabled={form.formState.isSubmitting}>
                Create key
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <SecretOnceDialog
        secret={secret}
        title="Your new API key"
        description="Give it to your agent as HALTWATCH_API_KEY."
        onClose={() => {
          setSecret(null);
          create.reset(); // drop the key from the mutation's cached result too
        }}
      >
        {secret && <SdkSnippet apiKey={secret} />}
      </SecretOnceDialog>

      <ConfirmDialog
        open={revoking !== null}
        onOpenChange={(open) => !open && setRevoking(null)}
        title={revoking ? `Revoke ${revoking.name}?` : "Revoke key?"}
        description="Agents using this key are refused from their next request. This can't be undone."
        confirmLabel="Revoke key"
        destructive
        pending={revoke.isPending}
        onConfirm={() => {
          if (!revoking) return;
          revoke.mutate(revoking.id, {
            onSuccess: () => {
              toast.success("Key revoked");
              setRevoking(null);
            },
            onError: showError,
          });
        }}
      />
    </div>
  );
}
