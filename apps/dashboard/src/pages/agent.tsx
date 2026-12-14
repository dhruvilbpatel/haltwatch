import { Link } from "@tanstack/react-router";
import { ApiError } from "@/api/client";
import { useAgent } from "@/api/queries/agents";
import { useWorkspace } from "@/api/queries/workspaces";
import {
  AgentStateBadge,
  ConnectionBadge,
  ControlStatusBadge,
  HealthBadge,
} from "@/components/agents/agent-badges";
import { AgentBudgetsCard } from "@/components/agents/agent-budgets-card";
import { ApprovalsBanner } from "@/components/agents/approvals-banner";
import { CommandHistory } from "@/components/agents/command-history";
import { ConnectionCard } from "@/components/agents/connection-card";
import { ControlBar } from "@/components/agents/control-bar";
import { FailureModeCard } from "@/components/agents/failure-mode-card";
import { HealthCard } from "@/components/agents/health-card";
import { ToolRulesCard } from "@/components/agents/tool-rules-card";
import { NotFoundPage } from "@/components/common/not-found";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { Stat } from "@/components/common/stat";
import { RunsTable } from "@/components/runs/runs-table";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { agentLiveState } from "@/lib/agent-state";
import { formatMoney, formatRelative } from "@/lib/format";
import { frameworkFor } from "@/lib/frameworks";
import { useNow } from "@/lib/use-now";
import { AgentCostChart } from "@/pages/costs";

const CHART_DAYS = 14;

export function AgentPage({ workspaceId, agentId }: { workspaceId: string; agentId: string }) {
  const agent = useAgent(workspaceId, agentId);
  const workspace = useWorkspace(workspaceId);
  const now = useNow();

  if (agent.isPending) return <Skeleton className="h-96 w-full" />;
  if (agent.isError) {
    if (agent.error instanceof ApiError && agent.error.status === 404) {
      return <NotFoundPage title="Agent not found" />;
    }
    return <QueryError error={agent.error} onRetry={() => void agent.refetch()} />;
  }
  const data = agent.data;
  const canWrite = workspace.data?.role === "owner";

  return (
    <div className="grid gap-6">
      <PageHeader
        title={data.name}
        description={
          <span className="flex flex-wrap items-center gap-1.5">
            <AgentStateBadge state={agentLiveState(data, now)} />
            <HealthBadge health={data.health} lastSeenAt={data.last_seen_at} now={now} />
            <ControlStatusBadge status={data.status} cause={data.status_cause} />
            <ConnectionBadge connection={data.connection} />
            {data.connection === "sdk" && <span>· {frameworkFor(data).label}</span>}
          </span>
        }
      />
      <ControlBar workspaceId={workspaceId} agent={data} canWrite={canWrite} />
      <ApprovalsBanner workspaceId={workspaceId} agentId={agentId} count={data.pending_approvals} />
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Stat label="Cost today" value={formatMoney(data.today_cost_usd)} />
        <Stat label="Runs today" value={data.today_runs} />
        <Stat label="Running now" value={data.running_runs} />
        <Stat label="Last seen" value={formatRelative(data.last_seen_at, now)} />
      </div>
      <ConnectionCard agent={data} now={now} />
      <Card>
        <CardHeader>
          <CardTitle>Cost, last {CHART_DAYS} days</CardTitle>
        </CardHeader>
        <CardContent>
          {workspace.data ? (
            <AgentCostChart
              workspaceId={workspaceId}
              agentId={agentId}
              agentName={data.name}
              timeZone={workspace.data.time_zone}
              days={CHART_DAYS}
            />
          ) : (
            <Skeleton className="h-72 w-full" />
          )}
        </CardContent>
      </Card>
      <div className="grid gap-6 lg:grid-cols-2">
        <AgentBudgetsCard workspaceId={workspaceId} agentId={agentId} />
        <FailureModeCard workspaceId={workspaceId} agent={data} canWrite={canWrite} />
        <ToolRulesCard workspaceId={workspaceId} agentId={agentId} canWrite={canWrite} />
        {workspace.data ? (
          <HealthCard
            // Server values reset the form: a save or a live update shows what was stored.
            key={`${data.lifecycle}:${JSON.stringify(data.health_settings)}`}
            workspaceId={workspaceId}
            agent={data}
            defaults={workspace.data}
            canWrite={canWrite}
          />
        ) : (
          <Skeleton className="h-64 w-full" />
        )}
      </div>
      <section className="grid gap-3">
        <h2 className="text-base font-semibold">Command history</h2>
        <CommandHistory workspaceId={workspaceId} agentId={agentId} />
      </section>
      <div className="grid gap-3">
        <div className="flex items-center justify-between">
          <h2 className="text-base font-semibold">Runs</h2>
          <Button asChild variant="outline" size="sm">
            <Link to="/w/$workspaceId/runs" params={{ workspaceId }} search={{ agent: agentId }}>
              Open in runs
            </Link>
          </Button>
        </div>
        <RunsTable workspaceId={workspaceId} filters={{ agentId }} showAgent={false} />
      </div>
    </div>
  );
}
