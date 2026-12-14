import { BanIcon, CheckIcon, HandIcon } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { useDeleteToolRule, useToolRules } from "@/api/queries/tool-rules";
import type { RuleAction, ToolRule } from "@/api/types";
import { RULE_ACTION_LABEL, ToolRuleDialog } from "@/components/agents/tool-rule-dialog";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { QueryError } from "@/components/common/query-error";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
import { formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

const ACTION_ICON: Record<RuleAction, typeof CheckIcon> = {
  allow: CheckIcon,
  deny: BanIcon,
  approve: HandIcon,
};

export function ToolRulesCard({
  workspaceId,
  agentId,
  canWrite,
}: {
  workspaceId: string;
  agentId: string;
  canWrite: boolean;
}) {
  const rules = useToolRules(workspaceId, agentId);
  const remove = useDeleteToolRule(workspaceId, agentId);
  const now = useNow();
  const [editing, setEditing] = useState<ToolRule | "new" | null>(null);
  const [deleting, setDeleting] = useState<ToolRule | null>(null);

  if (rules.isPending) return <Skeleton className="h-48 w-full" />;
  if (rules.isError) {
    return <QueryError error={rules.error} onRetry={() => void rules.refetch()} />;
  }
  const data = rules.data;
  const needsApproval = data.rules.some((r) => r.action === "approve");

  const confirmDelete = async () => {
    if (!deleting) return;
    try {
      await remove.mutateAsync(deleting.id);
      toast.success("Rule deleted");
      setDeleting(null);
    } catch (error) {
      showError(error);
    }
  };

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between">
        <CardTitle>Tool rules</CardTitle>
        {canWrite && (
          <Button size="sm" onClick={() => setEditing("new")}>
            Add rule
          </Button>
        )}
      </CardHeader>
      <CardContent className="grid gap-3">
        {!data.sdk && (
          <Alert>
            <AlertDescription>
              Rules apply only to agents using the Haltwatch SDK. This agent sends OpenTelemetry
              only.
            </AlertDescription>
          </Alert>
        )}
        {data.failure_mode === "fail_open" && data.rules.length > 0 && (
          <Alert>
            <AlertDescription>
              This agent is fail-open: if Haltwatch can't be reached when it starts, its tools run
              unchecked until it reaches Haltwatch and loads these rules. To refuse tool calls until
              then, start the agent with HALTWATCH_FAILURE_MODE=fail_closed.
            </AlertDescription>
          </Alert>
        )}
        {needsApproval && data.owners_linked === 0 && (
          <Alert>
            <AlertDescription>
              No owner has Telegram linked, so approvals can only be decided on the Approvals page.
            </AlertDescription>
          </Alert>
        )}
        {data.rules.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            No rules: every tool runs. Add a rule to deny a tool or ask before it runs.
          </p>
        ) : (
          <Table aria-label="Tool rules">
            <TableHeader>
              <TableRow>
                <TableHead>Pattern</TableHead>
                <TableHead>Action</TableHead>
                <TableHead>Timeout</TableHead>
                <TableHead>Added</TableHead>
                {canWrite && <TableHead className="sr-only">Actions</TableHead>}
              </TableRow>
            </TableHeader>
            <TableBody>
              {data.rules.map((rule) => {
                const Icon = ACTION_ICON[rule.action];
                return (
                  <TableRow key={rule.id}>
                    <TableCell className="font-mono">{rule.pattern}</TableCell>
                    <TableCell>
                      <span className="inline-flex items-center gap-1.5">
                        <Icon className="size-4" aria-hidden />
                        {RULE_ACTION_LABEL[rule.action]}
                      </span>
                    </TableCell>
                    <TableCell>
                      {rule.action === "approve" ? `${Math.round(rule.timeout_s / 60)} min` : "—"}
                    </TableCell>
                    <TableCell>
                      {rule.created_by_email ?? "someone"}, {formatRelative(rule.created_at, now)}
                    </TableCell>
                    {canWrite && (
                      <TableCell className="text-right">
                        <Button variant="ghost" size="sm" onClick={() => setEditing(rule)}>
                          Edit
                        </Button>
                        <Button variant="ghost" size="sm" onClick={() => setDeleting(rule)}>
                          Delete
                        </Button>
                      </TableCell>
                    )}
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        )}
      </CardContent>
      {editing !== null && (
        <ToolRuleDialog
          key={editing === "new" ? "new" : editing.id}
          workspaceId={workspaceId}
          agentId={agentId}
          rule={editing === "new" ? undefined : editing}
          open
          onOpenChange={(open) => !open && setEditing(null)}
        />
      )}
      <ConfirmDialog
        open={deleting !== null}
        onOpenChange={(open) => !open && setDeleting(null)}
        title={`Delete the rule ${deleting?.pattern ?? ""}?`}
        description="Calls to matching tools will run without asking."
        confirmLabel="Delete rule"
        destructive
        pending={remove.isPending}
        onConfirm={() => void confirmDelete()}
      />
    </Card>
  );
}
