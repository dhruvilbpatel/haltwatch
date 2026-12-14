import { Link } from "@tanstack/react-router";
import { BotIcon } from "lucide-react";
import { useAgents } from "@/api/queries/agents";
import { useWorkspace } from "@/api/queries/workspaces";
import { AgentsTable } from "@/components/agents/agents-table";
import { EmptyState } from "@/components/common/empty-state";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { SdkSnippet } from "@/components/common/sdk-snippet";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";

export function AgentsPage({ workspaceId }: { workspaceId: string }) {
  const agents = useAgents(workspaceId);
  const workspace = useWorkspace(workspaceId);
  const canWrite = workspace.data?.role === "owner";

  if (agents.isPending) return <Skeleton className="h-64 w-full" />;
  if (agents.isError) return <QueryError error={agents.error} onRetry={() => void agents.refetch()} />;
  const items = agents.data.items;

  if (items.length === 0) {
    return (
      <div className="grid gap-6">
        <PageHeader title="Agents" />
        <EmptyState title="Connect your first agent" icon={<BotIcon />}>
          <p>Create an API key, then add two lines to your agent. It shows up here within seconds.</p>
          <SdkSnippet />
          {canWrite ? (
            <Button asChild>
              <Link to="/w/$workspaceId/settings" params={{ workspaceId }} search={{ tab: "keys" }}>
                Create an API key
              </Link>
            </Button>
          ) : (
            <p>Ask a workspace owner for an API key.</p>
          )}
        </EmptyState>
      </div>
    );
  }
  return (
    <div className="grid gap-6">
      <PageHeader
        title="Agents"
        description={`${items.length} agent${items.length === 1 ? "" : "s"} in this workspace`}
      />
      <AgentsTable workspaceId={workspaceId} agents={items} />
    </div>
  );
}
