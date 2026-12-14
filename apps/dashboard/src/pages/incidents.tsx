import { Link } from "@tanstack/react-router";
import { ShieldCheckIcon } from "lucide-react";
import { useAgents } from "@/api/queries/agents";
import { useIncidents } from "@/api/queries/incidents";
import { useWorkspace } from "@/api/queries/workspaces";
import { INCIDENT_TYPES, type IncidentType } from "@/api/types";
import { EmptyState } from "@/components/common/empty-state";
import { LoadMore } from "@/components/common/load-more";
import { PageHeader } from "@/components/common/page-header";
import { QueryError } from "@/components/common/query-error";
import { AlertingBanner } from "@/components/incidents/alerting-banner";
import {
  STATUS_FILTER_LABEL,
  STATUS_FILTERS,
  STATUS_LABEL,
  type StatusFilter,
  statusQuery,
  TYPE_LABEL,
} from "@/components/incidents/labels";
import { SeverityBadge } from "@/components/incidents/severity-badge";
import { ToldBadge } from "@/components/incidents/told-badge";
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
import { formatRelative } from "@/lib/format";
import { useNow } from "@/lib/use-now";

export interface IncidentListFilters {
  statusFilter: StatusFilter;
  type?: IncidentType;
  agentId?: string;
}

export function IncidentsPage({
  workspaceId,
  statusFilter,
  type,
  agentId,
  onFiltersChange,
}: IncidentListFilters & {
  workspaceId: string;
  onFiltersChange: (filters: IncidentListFilters) => void;
}) {
  const now = useNow();
  const agents = useAgents(workspaceId);
  const workspace = useWorkspace(workspaceId);
  const incidents = useIncidents(workspaceId, { status: statusQuery(statusFilter), type, agentId });
  const change = (next: Partial<IncidentListFilters>) =>
    onFiltersChange({ statusFilter, type, agentId, ...next });

  return (
    <div className="grid gap-6">
      <PageHeader title="Incidents" description="What went wrong, and what Haltwatch did about it." />
      <AlertingBanner workspaceId={workspaceId} canWrite={workspace.data?.role === "owner"} />
      <div className="flex flex-wrap gap-3">
        <div className="grid gap-1">
          <Label htmlFor="incident-status">Status</Label>
          <NativeSelect
            id="incident-status"
            value={statusFilter}
            onChange={(e) => change({ statusFilter: e.target.value as StatusFilter })}
          >
            {STATUS_FILTERS.map((f) => (
              <option key={f} value={f}>
                {STATUS_FILTER_LABEL[f]}
              </option>
            ))}
          </NativeSelect>
        </div>
        <div className="grid gap-1">
          <Label htmlFor="incident-type">Type</Label>
          <NativeSelect
            id="incident-type"
            value={type ?? ""}
            onChange={(e) => change({ type: (e.target.value || undefined) as IncidentType | undefined })}
          >
            <option value="">All types</option>
            {INCIDENT_TYPES.map((t) => (
              <option key={t} value={t}>
                {TYPE_LABEL[t]}
              </option>
            ))}
          </NativeSelect>
        </div>
        <div className="grid gap-1">
          <Label htmlFor="incident-agent">Agent</Label>
          <NativeSelect
            id="incident-agent"
            value={agentId ?? ""}
            onChange={(e) => change({ agentId: e.target.value || undefined })}
          >
            <option value="">All agents</option>
            {agents.data?.items.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name}
              </option>
            ))}
          </NativeSelect>
        </div>
      </div>
      {incidents.isPending ? (
        <Skeleton className="h-64 w-full" />
      ) : incidents.isError ? (
        <QueryError error={incidents.error} onRetry={() => void incidents.refetch()} />
      ) : incidents.data.pages[0]?.items.length === 0 ? (
        <EmptyState
          title={statusFilter === "active" ? "No open incidents" : "No incidents"}
          icon={<ShieldCheckIcon />}
        />
      ) : (
        <div className="grid gap-2">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Opened</TableHead>
                <TableHead>Severity</TableHead>
                <TableHead>Type</TableHead>
                <TableHead>Agent</TableHead>
                <TableHead>Summary</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Told</TableHead>
                <TableHead>What Haltwatch did</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {incidents.data.pages
                .flatMap((p) => p.items)
                .map((i) => (
                  <TableRow key={i.id}>
                    <TableCell title={i.opened_at}>{formatRelative(i.opened_at, now)}</TableCell>
                    <TableCell>
                      <SeverityBadge severity={i.severity} />
                    </TableCell>
                    <TableCell>{TYPE_LABEL[i.type]}</TableCell>
                    <TableCell>{i.agent?.name ?? "—"}</TableCell>
                    <TableCell className="max-w-96">
                      <Link
                        to="/w/$workspaceId/incidents/$incidentId"
                        params={{ workspaceId, incidentId: i.id }}
                        className="hover:underline"
                      >
                        {i.summary}
                      </Link>
                    </TableCell>
                    <TableCell>{STATUS_LABEL[i.status]}</TableCell>
                    <TableCell>
                      <ToldBadge told={i.told} />
                    </TableCell>
                    <TableCell className="text-muted-foreground">{i.action_taken ?? "—"}</TableCell>
                  </TableRow>
                ))}
            </TableBody>
          </Table>
          <LoadMore
            hasNextPage={incidents.hasNextPage}
            isFetchingNextPage={incidents.isFetchingNextPage}
            onLoadMore={() => void incidents.fetchNextPage()}
          />
        </div>
      )}
    </div>
  );
}
