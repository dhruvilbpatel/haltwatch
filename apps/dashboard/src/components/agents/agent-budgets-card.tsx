import { Link } from "@tanstack/react-router";
import { useBudgets } from "@/api/queries/budgets";
import { PERIOD_LABEL } from "@/components/budgets/budget-dialog";
import { BudgetStateBadge } from "@/components/budgets/budget-state-badge";
import { UsageBar } from "@/components/budgets/usage-bar";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";

export function AgentBudgetsCard({
  workspaceId,
  agentId,
}: {
  workspaceId: string;
  agentId: string;
}) {
  const budgets = useBudgets(workspaceId);
  const applying = (budgets.data ?? []).filter(
    (b) => b.scope.kind === "workspace" || b.scope.agent_id === agentId,
  );
  return (
    <Card role="region" aria-label="Budgets">
      <CardHeader>
        <CardTitle>Budgets</CardTitle>
      </CardHeader>
      <CardContent className="grid gap-3">
        {applying.length === 0 && (
          <p className="text-sm text-muted-foreground">No budget applies to this agent.</p>
        )}
        {applying.map((b) => (
          <div key={b.id} className="flex flex-wrap items-center justify-between gap-3">
            <span className="text-sm">
              {PERIOD_LABEL[b.period]} ·{" "}
              {b.scope.kind === "workspace" ? "whole workspace" : "this agent"}
            </span>
            <UsageBar budget={b} />
            <BudgetStateBadge state={b.state} />
          </div>
        ))}
        <Link to="/w/$workspaceId/budgets" params={{ workspaceId }} className="text-sm underline">
          Manage budgets
        </Link>
      </CardContent>
    </Card>
  );
}
