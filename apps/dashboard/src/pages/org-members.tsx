import { zodResolver } from "@hookform/resolvers/zod";
import { useState } from "react";
import { useForm } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";
import { ApiError } from "@/api/client";
import { useMe } from "@/api/queries/auth";
import {
  useAddUser,
  useOrgUsers,
  useOrgWorkspaces,
  useRemoveFromWorkspace,
  useResetPassword,
  useSetUserDisabled,
  useSetWorkspaceRole,
} from "@/api/queries/org";
import type { OrgRole, OrgUser, WorkspaceRole } from "@/api/types";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { FieldError } from "@/components/common/field-error";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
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
import { NativeSelect } from "@/components/ui/native-select";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { errorMessage, fieldErrors, showError } from "@/lib/errors";
import { formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";
import { ROLE_LABEL } from "@/pages/settings/members-tab";

const addSchema = z.object({
  email: z.string().trim().min(1, "Enter an email").max(320),
  role: z.enum(["member", "owner"]),
  workspaceId: z.string(),
  workspaceRole: z.enum(["viewer", "owner"]),
});
type AddValues = z.infer<typeof addSchema>;

function status(user: OrgUser): string {
  if (user.disabled_at) return "Disabled";
  if (user.must_change_password) return "Must change password";
  return "Active";
}

function AddPersonDialog({
  open,
  onOpenChange,
  onAdded,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onAdded: (email: string, temporaryPassword: string) => void;
}) {
  const workspaces = useOrgWorkspaces();
  const addUser = useAddUser();
  const setRole = useSetWorkspaceRole();
  const [formError, setFormError] = useState<string | null>(null);
  const form = useForm<AddValues>({
    resolver: zodResolver(addSchema),
    defaultValues: {
      email: "",
      role: "member",
      workspaceId: "",
      workspaceRole: "viewer",
    },
  });
  const close = () => {
    form.reset();
    setFormError(null);
    onOpenChange(false);
  };
  const onSubmit = form.handleSubmit(async (values) => {
    setFormError(null);
    try {
      const created = await addUser.mutateAsync({
        email: values.email,
        role: values.role as OrgRole,
      });
      if (values.workspaceId) {
        await setRole
          .mutateAsync({
            userId: created.user.id,
            workspaceId: values.workspaceId,
            role: values.workspaceRole as WorkspaceRole,
          })
          .catch(showError); // the person exists either way; the role can be set again later
      }
      addUser.reset();
      close();
      onAdded(created.user.email, created.temporary_password);
    } catch (error) {
      if (
        error instanceof ApiError &&
        (error.status === 409 || error.status === 422)
      ) {
        form.setError("email", {
          message: fieldErrors(error).email ?? error.message,
        });
      } else {
        setFormError(errorMessage(error));
      }
    }
  });

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => (next ? onOpenChange(true) : close())}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Add a person</DialogTitle>
          <DialogDescription>
            They get a temporary password to share with them privately, and
            choose their own the first time they sign in.
          </DialogDescription>
        </DialogHeader>
        <form className="grid gap-4" onSubmit={onSubmit} noValidate>
          <div className="grid gap-2">
            <Label htmlFor="person-email">Email</Label>
            <Input
              id="person-email"
              type="email"
              autoComplete="off"
              {...form.register("email")}
            />
            <FieldError message={form.formState.errors.email?.message} />
          </div>
          <div className="grid gap-2">
            <Label htmlFor="person-role">Organization role</Label>
            <NativeSelect id="person-role" {...form.register("role")}>
              <option value="member">Member</option>
              <option value="owner">
                Owner (manages people and workspaces)
              </option>
            </NativeSelect>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="grid gap-2">
              <Label htmlFor="person-workspace">Workspace</Label>
              <NativeSelect
                id="person-workspace"
                {...form.register("workspaceId")}
              >
                <option value="">None yet</option>
                {(workspaces.data ?? []).map((workspace) => (
                  <option key={workspace.id} value={workspace.id}>
                    {workspace.name}
                  </option>
                ))}
              </NativeSelect>
            </div>
            <div className="grid gap-2">
              <Label htmlFor="person-workspace-role">Workspace role</Label>
              <NativeSelect
                id="person-workspace-role"
                {...form.register("workspaceRole")}
              >
                <option value="viewer">Viewer</option>
                <option value="owner">Owner</option>
              </NativeSelect>
            </div>
          </div>
          <FieldError message={formError ?? undefined} />
          <DialogFooter>
            <Button type="button" variant="outline" onClick={close}>
              Cancel
            </Button>
            <Button type="submit" disabled={form.formState.isSubmitting}>
              Add person
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function AccessDialog({
  person,
  onClose,
}: {
  person: OrgUser | null;
  onClose: () => void;
}) {
  const workspaces = useOrgWorkspaces();
  const setRole = useSetWorkspaceRole();
  const remove = useRemoveFromWorkspace();
  const [workspaceId, setWorkspaceId] = useState("");
  const [role, setNewRole] = useState<WorkspaceRole>("viewer");
  const [removing, setRemoving] = useState<{
    workspaceId: string;
    name: string;
  } | null>(null);
  if (!person) return null;
  const memberOf = new Set(person.workspaces.map((w) => w.workspace_id));
  const available = (workspaces.data ?? []).filter((w) => !memberOf.has(w.id));
  const done = {
    onSuccess: () => toast.success("Access updated"),
    onError: showError,
  };
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Workspace access for {person.email}</DialogTitle>
          <DialogDescription>
            Owners can change a workspace; viewers can only look.
          </DialogDescription>
        </DialogHeader>
        <ul className="grid gap-2">
          {person.workspaces.length === 0 && (
            <li className="text-sm text-muted-foreground">
              No workspaces yet.
            </li>
          )}
          {person.workspaces.map((membership) => (
            <li
              key={membership.workspace_id}
              className="flex items-center gap-2"
            >
              <span className="flex-1 truncate">{membership.name}</span>
              <NativeSelect
                aria-label={`Role in ${membership.name}`}
                className="w-28"
                value={membership.role}
                onChange={(event) =>
                  setRole.mutate(
                    {
                      userId: person.id,
                      workspaceId: membership.workspace_id,
                      role: event.target.value as WorkspaceRole,
                    },
                    done,
                  )
                }
              >
                <option value="owner">Owner</option>
                <option value="viewer">Viewer</option>
              </NativeSelect>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                aria-label={`Remove from ${membership.name}`}
                onClick={() =>
                  setRemoving({
                    workspaceId: membership.workspace_id,
                    name: membership.name,
                  })
                }
              >
                Remove
              </Button>
            </li>
          ))}
        </ul>
        {available.length > 0 && (
          <form
            className="flex items-end gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              if (!workspaceId) return;
              setRole.mutate(
                { userId: person.id, workspaceId, role },
                {
                  ...done,
                  onSuccess: () => {
                    setWorkspaceId("");
                    done.onSuccess();
                  },
                },
              );
            }}
          >
            <div className="grid flex-1 gap-1.5">
              <Label htmlFor="access-workspace">Add to workspace</Label>
              <NativeSelect
                id="access-workspace"
                value={workspaceId}
                onChange={(event) => setWorkspaceId(event.target.value)}
              >
                <option value="">Choose a workspace…</option>
                {available.map((workspace) => (
                  <option key={workspace.id} value={workspace.id}>
                    {workspace.name}
                  </option>
                ))}
              </NativeSelect>
            </div>
            <NativeSelect
              aria-label="Role"
              className="w-28"
              value={role}
              onChange={(event) =>
                setNewRole(event.target.value as WorkspaceRole)
              }
            >
              <option value="viewer">Viewer</option>
              <option value="owner">Owner</option>
            </NativeSelect>
            <Button type="submit" variant="outline" disabled={!workspaceId}>
              Add
            </Button>
          </form>
        )}
        <DialogFooter>
          <Button type="button" onClick={onClose}>
            Done
          </Button>
        </DialogFooter>
        <ConfirmDialog
          open={removing !== null}
          onOpenChange={(open) => !open && setRemoving(null)}
          title={
            removing
              ? `Remove ${person.email} from ${removing.name}?`
              : "Remove access?"
          }
          description="They lose access to this workspace at once. Their account stays."
          confirmLabel="Remove access"
          destructive
          pending={remove.isPending}
          onConfirm={() => {
            if (!removing) return;
            remove.mutate(
              { userId: person.id, workspaceId: removing.workspaceId },
              {
                ...done,
                onSuccess: () => {
                  setRemoving(null);
                  done.onSuccess();
                },
              },
            );
          }}
        />
      </DialogContent>
    </Dialog>
  );
}

function SelfAccessDialog({
  self,
  onClose,
}: {
  self: OrgUser | null;
  onClose: () => void;
}) {
  const workspaces = useOrgWorkspaces(self !== null);
  const setRole = useSetWorkspaceRole();
  const roles = new Map(
    self?.workspaces.map((w) => [w.workspace_id, w.role]) ?? [],
  );
  const notOwner = (workspaces.data ?? []).filter(
    (w) => roles.get(w.id) !== "owner",
  );
  return (
    <Dialog open={self !== null} onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>My workspace access</DialogTitle>
          <DialogDescription>
            As an organization owner you can add yourself to any workspace, or
            make yourself its owner.
          </DialogDescription>
        </DialogHeader>
        {notOwner.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            You already own every workspace.
          </p>
        ) : (
          <ul className="grid gap-2">
            {notOwner.map((w) => {
              const member = roles.has(w.id);
              const label = member
                ? `Make me owner of ${w.name}`
                : `Add me to ${w.name} as owner`;
              return (
                <li
                  key={w.id}
                  className="flex items-center justify-between gap-3"
                >
                  <span className="text-sm">
                    {w.name}
                    {member && (
                      <span className="text-muted-foreground"> · viewer</span>
                    )}
                  </span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    aria-label={label}
                    disabled={setRole.isPending || self === null}
                    onClick={() =>
                      self &&
                      setRole.mutate(
                        { userId: self.id, workspaceId: w.id, role: "owner" },
                        {
                          onSuccess: () =>
                            toast.success(`You now own ${w.name}`),
                          onError: showError,
                        },
                      )
                    }
                  >
                    {member ? "Make me owner" : "Add me"}
                  </Button>
                </li>
              );
            })}
          </ul>
        )}
      </DialogContent>
    </Dialog>
  );
}

export function OrgMembersPage() {
  const users = useOrgUsers();
  const me = useMe();
  const now = useNow();
  const reset = useResetPassword();
  const setDisabled = useSetUserDisabled();
  const [adding, setAdding] = useState(false);
  const [selfOpen, setSelfOpen] = useState(false);
  const [secret, setSecret] = useState<{
    email: string;
    password: string;
  } | null>(null);
  const [accessId, setAccessId] = useState<string | null>(null);
  const [resetting, setResetting] = useState<OrgUser | null>(null);
  const [toggling, setToggling] = useState<OrgUser | null>(null);

  if (users.isPending || me.isPending)
    return <Skeleton className="h-64 w-full" />;
  if (users.isError)
    return (
      <QueryError error={users.error} onRetry={() => void users.refetch()} />
    );
  if (me.isError)
    return <QueryError error={me.error} onRetry={() => void me.refetch()} />;
  const selfId = me.data.user.id;
  const accessFor = users.data.find((user) => user.id === accessId) ?? null;

  return (
    <div className="grid gap-6">
      <PageHeader
        title="People"
        description="Everyone in your organization, and which workspaces they can see."
        actions={
          <Button type="button" onClick={() => setAdding(true)}>
            Add person
          </Button>
        }
      />
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Email</TableHead>
            <TableHead>Organization role</TableHead>
            <TableHead>Status</TableHead>
            <TableHead>Last sign-in</TableHead>
            <TableHead>Workspaces</TableHead>
            <TableHead className="sr-only">Actions</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {users.data.map((user) => {
            const isSelf = user.id === selfId;
            return (
              <TableRow key={user.id}>
                <TableCell>
                  <span className="flex items-center gap-2">
                    {user.email}
                    {isSelf && <Badge variant="secondary">You</Badge>}
                  </span>
                </TableCell>
                <TableCell>
                  {user.role === "owner" ? "Owner" : "Member"}
                </TableCell>
                <TableCell>
                  <Badge variant={user.disabled_at ? "outline" : "secondary"}>
                    {status(user)}
                  </Badge>
                </TableCell>
                <TableCell>{formatRelative(user.last_login_at, now)}</TableCell>
                <TableCell>
                  <span className="flex flex-wrap gap-1">
                    {user.workspaces.map((w) => (
                      <Badge key={w.workspace_id} variant="outline">
                        {w.name} · {ROLE_LABEL[w.role]}
                      </Badge>
                    ))}
                  </span>
                </TableCell>
                <TableCell className="text-right">
                  {isSelf ? (
                    <span className="flex justify-end">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        onClick={() => setSelfOpen(true)}
                      >
                        My access
                      </Button>
                    </span>
                  ) : (
                    <span className="flex justify-end gap-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        aria-label={`Workspace access for ${user.email}`}
                        onClick={() => setAccessId(user.id)}
                      >
                        Access
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        aria-label={`Reset password for ${user.email}`}
                        onClick={() => setResetting(user)}
                      >
                        Reset password
                      </Button>
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        aria-label={`${user.disabled_at ? "Enable" : "Disable"} ${user.email}`}
                        onClick={() => setToggling(user)}
                      >
                        {user.disabled_at ? "Enable" : "Disable"}
                      </Button>
                    </span>
                  )}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>

      <AddPersonDialog
        open={adding}
        onOpenChange={setAdding}
        onAdded={(email, password) => setSecret({ email, password })}
      />
      <AccessDialog person={accessFor} onClose={() => setAccessId(null)} />
      <SelfAccessDialog
        self={
          selfOpen ? (users.data.find((u) => u.id === selfId) ?? null) : null
        }
        onClose={() => setSelfOpen(false)}
      />
      <SecretOnceDialog
        secret={secret?.password ?? null}
        title={
          secret
            ? `Temporary password for ${secret.email}`
            : "Temporary password"
        }
        description="Share it privately. They'll choose their own password when they first sign in."
        onClose={() => {
          setSecret(null);
          reset.reset();
        }}
      />
      <ConfirmDialog
        open={resetting !== null}
        onOpenChange={(open) => !open && setResetting(null)}
        title={
          resetting
            ? `Reset the password for ${resetting.email}?`
            : "Reset password?"
        }
        description="They're signed out everywhere and must choose a new password at their next sign-in."
        confirmLabel="Reset password"
        destructive
        pending={reset.isPending}
        onConfirm={() => {
          if (!resetting) return;
          const email = resetting.email;
          reset.mutate(resetting.id, {
            onSuccess: (result) => {
              setResetting(null);
              setSecret({ email, password: result.temporary_password });
            },
            onError: showError,
          });
        }}
      />
      <ConfirmDialog
        open={toggling !== null}
        onOpenChange={(open) => !open && setToggling(null)}
        title={
          toggling
            ? `${toggling.disabled_at ? "Enable" : "Disable"} ${toggling.email}?`
            : "Change access?"
        }
        description={
          toggling?.disabled_at
            ? "They can sign in again with their current password."
            : "They're signed out everywhere and can't sign in until you enable them again."
        }
        confirmLabel={toggling?.disabled_at ? "Enable" : "Disable"}
        destructive={!toggling?.disabled_at}
        pending={setDisabled.isPending}
        onConfirm={() => {
          if (!toggling) return;
          setDisabled.mutate(
            { userId: toggling.id, disabled: !toggling.disabled_at },
            {
              onSuccess: () => {
                toast.success(toggling.disabled_at ? "Enabled" : "Disabled");
                setToggling(null);
              },
              onError: showError,
            },
          );
        }}
      />
    </div>
  );
}
