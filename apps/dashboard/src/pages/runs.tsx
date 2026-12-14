import type { RunFilters } from "@/api/keys";
import { useAgents } from "@/api/queries/agents";
import { RUN_STATUSES, type RunStatus } from "@/api/types";
import { PageHeader } from "@/components/common/page-header";
import { RUN_STATUS_LABEL } from "@/components/runs/run-status-badge";
import { RunsTable } from "@/components/runs/runs-table";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";

export function RunsPage({
  workspaceId,
  agentId,
  status,
  onFiltersChange,
}: {
  workspaceId: string;
  agentId?: string;
  status?: RunStatus;
  onFiltersChange: (filters: RunFilters) => void;
}) {
  const agents = useAgents(workspaceId);
  return (
    <div className="grid gap-6">
      <PageHeader title="Runs" description="Every run in this workspace, newest first." />
      <div className="flex flex-wrap gap-4">
        <div className="grid gap-1.5">
          <Label htmlFor="run-agent">Agent</Label>
          <NativeSelect
            id="run-agent"
            className="w-56"
            value={agentId ?? ""}
            onChange={(event) =>
              onFiltersChange({ agentId: event.target.value || undefined, status })
            }
          >
            <option value="">All agents</option>
            {(agents.data?.items ?? []).map((agent) => (
              <option key={agent.id} value={agent.id}>
                {agent.name}
              </option>
            ))}
          </NativeSelect>
        </div>
        <div className="grid gap-1.5">
          <Label htmlFor="run-status">Status</Label>
          <NativeSelect
            id="run-status"
            className="w-44"
            value={status ?? ""}
            onChange={(event) =>
              onFiltersChange({
                agentId,
                status: (event.target.value || undefined) as RunStatus | undefined,
              })
            }
          >
            <option value="">All statuses</option>
            {RUN_STATUSES.map((value) => (
              <option key={value} value={value}>
                {RUN_STATUS_LABEL[value]}
              </option>
            ))}
          </NativeSelect>
        </div>
      </div>
      <RunsTable workspaceId={workspaceId} filters={{ agentId, status }} />
    </div>
  );
}
