import { WalletIcon } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { useBudgets, useDeleteBudget } from "@/api/queries/budgets";
import { useWorkspace } from "@/api/queries/workspaces";
import type { Budget } from "@/api/types";
import {
  ACTION_LABEL,
  BudgetDialog,
  PERIOD_LABEL,
} from "@/components/budgets/budget-dialog";
import { BudgetStateBadge } from "@/components/budgets/budget-state-badge";
import { UsageBar } from "@/components/budgets/usage-bar";
import { ConfirmDialog } from "@/components/common/confirm-dialog";
import { EmptyState } from "@/components/common/empty-state";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { Button } from "@/components/ui/button";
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
import { formatUntil } from "@/lib/format";
import { formatAmount } from "@/lib/money";
import { useNow } from "@/lib/use-now";

function BudgetTable({
  label,
  budgets,
  timeZone,
  canWrite,
  onEdit,
  onDelete,
}: {
  label: string;
  budgets: Budget[];
  timeZone: string;
  canWrite: boolean;
  onEdit: (b: Budget) => void;
  onDelete: (b: Budget) => void;
}) {
  const now = useNow();
  return (
    <Table aria-label={label}>
      <TableHeader>
        <TableRow>
          <TableHead>Applies to</TableHead>
          <TableHead>Period</TableHead>
          <TableHead>Limit</TableHead>
          <TableHead>Usage</TableHead>
          <TableHead>When it runs out</TableHead>
          <TableHead>State</TableHead>
          {canWrite && <TableHead className="sr-only">Actions</TableHead>}
        </TableRow>
      </TableHeader>
      <TableBody>
        {budgets.map((b) => (
          <TableRow key={b.id}>
            <TableCell>{b.scope.agent_name ?? "Whole workspace"}</TableCell>
            <TableCell>{PERIOD_LABEL[b.period]}</TableCell>
            <TableCell className="tabular">
              {formatAmount(b.limit, b.currency)}
            </TableCell>
            <TableCell>
              <UsageBar budget={b} />
              {b.period_end && (
                <div className="text-xs text-muted-foreground">
                  Resets {formatUntil(b.period_end, now)} ({timeZone})
                </div>
              )}
            </TableCell>
            <TableCell>{ACTION_LABEL[b.action_on_exceed]}</TableCell>
            <TableCell>
              <BudgetStateBadge state={b.state} />
            </TableCell>
            {canWrite && (
              <TableCell className="text-right">
                <span className="flex justify-end gap-1">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    aria-label={`Edit the ${PERIOD_LABEL[b.period].toLowerCase()} budget for ${b.scope.agent_name ?? "the workspace"}`}
                    onClick={() => onEdit(b)}
                  >
                    Edit
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    aria-label={`Delete the ${PERIOD_LABEL[b.period].toLowerCase()} budget for ${b.scope.agent_name ?? "the workspace"}`}
                    onClick={() => onDelete(b)}
                  >
                    Delete
                  </Button>
                </span>
              </TableCell>
            )}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

export function BudgetsPage({ workspaceId }: { workspaceId: string }) {
  const budgets = useBudgets(workspaceId);
  const workspace = useWorkspace(workspaceId);
  const remove = useDeleteBudget(workspaceId);
  const [adding, setAdding] = useState(false);
  const [editing, setEditing] = useState<Budget | null>(null);
  const [deleting, setDeleting] = useState<Budget | null>(null);

  if (budgets.isPending || workspace.isPending)
    return <Skeleton className="h-64 w-full" />;
  if (budgets.isError)
    return (
      <QueryError
        error={budgets.error}
        onRetry={() => void budgets.refetch()}
      />
    );
  if (workspace.isError)
    return (
      <QueryError
        error={workspace.error}
        onRetry={() => void workspace.refetch()}
      />
    );
  const canWrite = workspace.data.role === "owner";
  const { currency, time_zone: timeZone } = workspace.data;
  const own = budgets.data.filter((b) => b.scope.kind === "workspace");
  const agents = budgets.data.filter((b) => b.scope.kind === "agent");

  return (
    <div className="grid gap-6">
      <PageHeader
        title="Budgets"
        description={`Spend limits in ${currency}, checked before each model call.`}
        actions={
          canWrite && (
            <Button type="button" onClick={() => setAdding(true)}>
              Add budget
            </Button>
          )
        }
      />
      {budgets.data.length === 0 ? (
        <EmptyState title="No budgets yet" icon={<WalletIcon />}>
          <p>
            A budget caps spend per run, day or month, for the whole workspace
            or one agent. When it runs out, Haltwatch pauses the agent, kills it,
            stops the run or just alerts you.
          </p>
        </EmptyState>
      ) : (
        <>
          <section className="grid gap-2">
            <h2 className="text-base font-semibold">Workspace</h2>
            <BudgetTable
              label="Workspace budgets"
              budgets={own}
              timeZone={timeZone}
              canWrite={canWrite}
              onEdit={setEditing}
              onDelete={setDeleting}
            />
          </section>
          <section className="grid gap-2">
            <h2 className="text-base font-semibold">Agents</h2>
            <BudgetTable
              label="Agent budgets"
              budgets={agents}
              timeZone={timeZone}
              canWrite={canWrite}
              onEdit={setEditing}
              onDelete={setDeleting}
            />
          </section>
        </>
      )}
      <BudgetDialog
        workspaceId={workspaceId}
        currency={currency}
        open={adding}
        onOpenChange={setAdding}
      />
      {editing && (
        <BudgetDialog
          key={editing.id}
          workspaceId={workspaceId}
          currency={currency}
          budget={editing}
          open
          onOpenChange={(open) => !open && setEditing(null)}
        />
      )}
      <ConfirmDialog
        open={deleting !== null}
        onOpenChange={(open) => !open && setDeleting(null)}
        title="Delete this budget?"
        description="Agents it paused stay paused until you resume them."
        confirmLabel="Delete budget"
        destructive
        pending={remove.isPending}
        onConfirm={() => {
          if (!deleting) return;
          remove.mutate(deleting.id, {
            onSuccess: () => {
              toast.success("Budget deleted");
              setDeleting(null);
            },
            onError: showError,
          });
        }}
      />
    </div>
  );
}
