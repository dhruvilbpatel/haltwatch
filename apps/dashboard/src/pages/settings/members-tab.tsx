import { useState } from "react";
import { toast } from "sonner";
import { useOrgUsers, useRemoveFromWorkspace, useSetWorkspaceRole } from "@/api/queries/org";
import { useWorkspaceMembers } from "@/api/queries/workspaces";
import type { WorkspaceMember, WorkspaceRole } from "@/api/types";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { QueryError } from "@/components/common/query-error";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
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
import { showError } from "@/lib/errors";

export const ROLE_LABEL: Record<WorkspaceRole, string> = { owner: "Owner", viewer: "Viewer" };

export function MembersTab({
  workspaceId,
  isOrgOwner,
  currentUserId,
}: {
  workspaceId: string;
  isOrgOwner: boolean;
  currentUserId: string | null;
}) {
  const members = useWorkspaceMembers(workspaceId);
  const people = useOrgUsers(isOrgOwner);
  const setRole = useSetWorkspaceRole();
  const remove = useRemoveFromWorkspace();
  const [removing, setRemoving] = useState<WorkspaceMember | null>(null);
  const [newUserId, setNewUserId] = useState("");
  const [newRole, setNewRole] = useState<WorkspaceRole>("viewer");

  if (members.isPending) return <Skeleton className="h-32 w-full" />;
  if (members.isError) return <QueryError error={members.error} onRetry={() => void members.refetch()} />;

  const memberIds = new Set(members.data.map((m) => m.user_id));
  const candidates = (people.data ?? []).filter((p) => !memberIds.has(p.id) && !p.disabled_at);

  const changeRole = (userId: string, role: WorkspaceRole) =>
    setRole.mutate(
      { userId, workspaceId, role },
      { onSuccess: () => toast.success("Role updated"), onError: showError },
    );

  return (
    <div className="grid gap-4">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Person</TableHead>
            <TableHead>Role</TableHead>
            {isOrgOwner && <TableHead className="sr-only">Actions</TableHead>}
          </TableRow>
        </TableHeader>
        <TableBody>
          {members.data.map((member) => {
            const isSelf = member.user_id === currentUserId;
            const editable = isOrgOwner && !isSelf;
            return (
              <TableRow key={member.user_id}>
                <TableCell>
                  <span className="flex items-center gap-2">
                    {member.email}
                    {isSelf && <Badge variant="secondary">You</Badge>}
                    {member.disabled && <Badge variant="outline">Disabled</Badge>}
                  </span>
                </TableCell>
                <TableCell>
                  {editable ? (
                    <NativeSelect
                      aria-label={`Role for ${member.email}`}
                      className="w-32"
                      value={member.role}
                      onChange={(event) => changeRole(member.user_id, event.target.value as WorkspaceRole)}
                    >
                      <option value="owner">Owner</option>
                      <option value="viewer">Viewer</option>
                    </NativeSelect>
                  ) : (
                    ROLE_LABEL[member.role]
                  )}
                </TableCell>
                {isOrgOwner && (
                  <TableCell className="text-right">
                    {editable && (
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        aria-label={`Remove ${member.email}`}
                        onClick={() => setRemoving(member)}
                      >
                        Remove
                      </Button>
                    )}
                  </TableCell>
                )}
              </TableRow>
            );
          })}
        </TableBody>
      </Table>

      {isOrgOwner ? (
        <form
          className="flex flex-wrap items-end gap-3"
          onSubmit={(event) => {
            event.preventDefault();
            if (!newUserId) return;
            setRole.mutate(
              { userId: newUserId, workspaceId, role: newRole },
              {
                onSuccess: () => {
                  toast.success("Access given");
                  setNewUserId("");
                },
                onError: showError,
              },
            );
          }}
        >
          <div className="grid gap-1.5">
            <Label htmlFor="member-person">Person</Label>
            <NativeSelect
              id="member-person"
              className="w-64"
              value={newUserId}
              onChange={(event) => setNewUserId(event.target.value)}
            >
              <option value="">Choose someone…</option>
              {candidates.map((person) => (
                <option key={person.id} value={person.id}>
                  {person.email}
                </option>
              ))}
            </NativeSelect>
          </div>
          <div className="grid gap-1.5">
            <Label htmlFor="member-role">Role</Label>
            <NativeSelect
              id="member-role"
              className="w-32"
              value={newRole}
              onChange={(event) => setNewRole(event.target.value as WorkspaceRole)}
            >
              <option value="viewer">Viewer</option>
              <option value="owner">Owner</option>
            </NativeSelect>
          </div>
          <Button type="submit" variant="outline" disabled={!newUserId || setRole.isPending}>
            Give access
          </Button>
        </form>
      ) : (
        <p className="text-sm text-muted-foreground">
          Organization owners manage who has access to this workspace.
        </p>
      )}

      <ConfirmDialog
        open={removing !== null}
        onOpenChange={(open) => !open && setRemoving(null)}
        title={removing ? `Remove ${removing.email}?` : "Remove access?"}
        description="They lose access to this workspace at once. Their account stays."
        confirmLabel="Remove access"
        destructive
        pending={remove.isPending}
        onConfirm={() => {
          if (!removing) return;
          remove.mutate(
            { userId: removing.user_id, workspaceId },
            {
              onSuccess: () => {
                toast.success("Access removed");
                setRemoving(null);
              },
              onError: showError,
            },
          );
        }}
      />
    </div>
  );
}
