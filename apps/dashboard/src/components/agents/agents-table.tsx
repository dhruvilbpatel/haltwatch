import { Link } from "@tanstack/react-router";
import { TriangleAlertIcon } from "lucide-react";
import type { Agent } from "@/api/types";
import {
  AgentStateBadge,
  ConnectionBadge,
  ControlStatusBadge,
  HealthBadge,
} from "@/components/agents/agent-badges";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { agentLiveState } from "@/lib/agent-state";
import { formatMoney, formatRelative } from "@/lib/format";
import { frameworkFor } from "@/lib/frameworks";
import { useNow } from "@/lib/use-now";

export function AgentsTable({ workspaceId, agents }: { workspaceId: string; agents: Agent[] }) {
  const now = useNow();
  const sorted = [...agents].sort((a, b) => a.name.localeCompare(b.name));
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Name</TableHead>
          <TableHead>State</TableHead>
          <TableHead>Health</TableHead>
          <TableHead>Connection</TableHead>
          <TableHead>Framework</TableHead>
          <TableHead>Last seen</TableHead>
          <TableHead className="text-right">Runs today</TableHead>
          <TableHead className="text-right">Cost today</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {sorted.map((agent) => (
          <TableRow key={agent.id}>
            <TableCell>
              <Link
                to="/w/$workspaceId/agents/$agentId"
                params={{ workspaceId, agentId: agent.id }}
                className="font-medium hover:underline"
              >
                {agent.name}
              </Link>
              {agent.open_incidents > 0 && (
                <Link
                  to="/w/$workspaceId/incidents"
                  params={{ workspaceId }}
                  search={{ agent: agent.id }}
                  className="ml-2 inline-flex items-center gap-1 text-xs text-severity-critical"
                >
                  <TriangleAlertIcon aria-hidden className="size-3" />
                  {agent.open_incidents}
                  <span className="sr-only"> open incidents</span>
                </Link>
              )}
            </TableCell>
            <TableCell>
              <span className="flex items-center gap-1.5">
                <AgentStateBadge state={agentLiveState(agent, now)} />
                <ControlStatusBadge status={agent.status} cause={agent.status_cause} />
                {agent.pending_command && (
                  <span className="text-xs text-muted-foreground">Waiting to confirm</span>
                )}
              </span>
            </TableCell>
            <TableCell>
              <HealthBadge health={agent.health} lastSeenAt={agent.last_seen_at} now={now} />
            </TableCell>
            <TableCell>
              <ConnectionBadge connection={agent.connection} />
            </TableCell>
            <TableCell className="text-muted-foreground" title={agent.framework_version ?? undefined}>
              {agent.connection === "sdk" ? frameworkFor(agent).label : "—"}
            </TableCell>
            <TableCell title={agent.last_seen_at ?? undefined}>
              {formatRelative(agent.last_seen_at, now)}
            </TableCell>
            <TableCell className="tabular text-right">{agent.today_runs}</TableCell>
            <TableCell className="tabular text-right">{formatMoney(agent.today_cost_usd)}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
