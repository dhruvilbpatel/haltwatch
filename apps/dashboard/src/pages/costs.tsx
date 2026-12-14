import { useAgents } from "@/api/queries/agents";
import { useCosts } from "@/api/queries/costs";
import { useWorkspace } from "@/api/queries/workspaces";
import { EmptyState } from "@/components/common/empty-state";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { CostChart } from "@/components/costs/cost-chart";
import { agentTotals, buildChartRows, chartSeries } from "@/components/costs/cost-data";
import { CostTable } from "@/components/costs/cost-table";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { addDays, dayRange, todayIn } from "@/lib/dates";
import { COST_RANGES, type CostRange } from "@/lib/routes";

export { COST_RANGES, type CostRange };

/** The agent page's chart: one agent, the last `days` days, in the workspace's days. */
export function AgentCostChart({
  workspaceId,
  agentId,
  agentName,
  timeZone,
  days,
}: {
  workspaceId: string;
  agentId: string;
  agentName: string;
  timeZone: string;
  days: number;
}) {
  const to = todayIn(timeZone);
  const from = addDays(to, -(days - 1));
  const costs = useCosts(workspaceId, { from, to, groupBy: "agent" });
  if (costs.isPending) return <Skeleton className="h-72 w-full" />;
  if (costs.isError) return <QueryError error={costs.error} onRetry={() => void costs.refetch()} />;
  const rows = costs.data.rows.filter((row) => row.agent_id === agentId);
  return (
    <CostChart
      data={buildChartRows(rows, dayRange(from, to))}
      series={[{ id: agentId, name: agentName }]}
    />
  );
}

function CostsView({
  workspaceId,
  timeZone,
  range,
}: {
  workspaceId: string;
  timeZone: string;
  range: CostRange;
}) {
  const to = todayIn(timeZone);
  const from = addDays(to, -(range - 1));
  const costs = useCosts(workspaceId, { from, to, groupBy: "agent" });
  const agents = useAgents(workspaceId);
  if (costs.isPending) return <Skeleton className="h-96 w-full" />;
  if (costs.isError) return <QueryError error={costs.error} onRetry={() => void costs.refetch()} />;
  const names = new Map((agents.data?.items ?? []).map((agent) => [agent.id, agent.name]));
  const totals = agentTotals(costs.data.rows, names);
  if (totals.length === 0) {
    return (
      <EmptyState title="No costs in this range">
        <p>Costs appear once agents report priced model calls.</p>
      </EmptyState>
    );
  }
  return (
    <div className="grid gap-6">
      <CostChart data={buildChartRows(costs.data.rows, dayRange(from, to))} series={chartSeries(totals)} />
      <CostTable totals={totals} />
    </div>
  );
}

export function CostsPage({
  workspaceId,
  range,
  onRangeChange,
}: {
  workspaceId: string;
  range: CostRange;
  onRangeChange: (range: CostRange) => void;
}) {
  const workspace = useWorkspace(workspaceId);
  return (
    <div className="grid gap-6">
      <PageHeader
        title="Costs"
        description={
          workspace.data
            ? `Daily cost in USD, by agent. Days follow the workspace's time zone (${workspace.data.time_zone}).`
            : "Daily cost in USD, by agent."
        }
        actions={
          <div className="flex gap-1" role="group" aria-label="Date range">
            {COST_RANGES.map((value) => (
              <Button
                key={value}
                type="button"
                size="sm"
                variant={value === range ? "secondary" : "ghost"}
                aria-pressed={value === range}
                onClick={() => onRangeChange(value)}
              >
                {value} days
              </Button>
            ))}
          </div>
        }
      />
      {workspace.isError && (
        <QueryError error={workspace.error} onRetry={() => void workspace.refetch()} />
      )}
      {workspace.data && (
        <CostsView workspaceId={workspaceId} timeZone={workspace.data.time_zone} range={range} />
      )}
    </div>
  );
}
