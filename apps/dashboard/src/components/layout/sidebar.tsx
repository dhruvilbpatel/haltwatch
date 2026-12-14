import { Link } from "@tanstack/react-router";
import {
  ActivityIcon,
  BotIcon,
  CirclePlusIcon,
  CoinsIcon,
  HandIcon,
  SettingsIcon,
  SirenIcon,
  TagIcon,
  UsersIcon,
  WalletIcon,
} from "lucide-react";
import type { ReactNode } from "react";
import { useApprovalSummary } from "@/api/queries/approvals";
import { useIncidentSummary } from "@/api/queries/incidents";
import type { Me } from "@/api/types";
import { WorkspaceSwitcher } from "@/components/layout/workspace-switcher";

const LINK = "flex items-center gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-accent [&_svg]:size-4";
const ACTIVE = { className: "bg-accent font-medium" };

function IncidentsLink({ workspaceId, onNavigate }: { workspaceId: string; onNavigate?: () => void }) {
  const summary = useIncidentSummary(workspaceId);
  const open = summary.data?.open ?? 0;
  return (
    <Link to="/w/$workspaceId/incidents" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
      <SirenIcon /> Incidents
      {open > 0 && (
        <span className="ml-auto rounded-full bg-destructive px-1.5 text-xs font-medium text-destructive-foreground">
          {open}
          <span className="sr-only"> open incidents</span>
        </span>
      )}
    </Link>
  );
}

function ApprovalsLink({ workspaceId, onNavigate }: { workspaceId: string; onNavigate?: () => void }) {
  const summary = useApprovalSummary(workspaceId);
  const pending = summary.data?.pending ?? 0;
  return (
    <Link to="/w/$workspaceId/approvals" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
      <HandIcon /> Approvals
      {pending > 0 && (
        <span className="ml-auto rounded-full bg-primary px-1.5 text-xs font-medium text-primary-foreground">
          {pending}
          <span className="sr-only"> pending approvals</span>
        </span>
      )}
    </Link>
  );
}

function Section({ title, children }: { title?: string; children: ReactNode }) {
  return (
    <div className="grid gap-0.5">
      {title && (
        <div className="px-2 pb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">
          {title}
        </div>
      )}
      {children}
    </div>
  );
}

export function Sidebar({
  me,
  workspaceId,
  onNavigate,
}: {
  me: Me;
  workspaceId: string | null;
  onNavigate?: () => void;
}) {
  return (
    <nav aria-label="Main" className="flex h-full flex-col gap-5 p-3">
      <div className="px-2 pt-1 text-base font-semibold tracking-tight">Haltwatch</div>
      {me.workspaces.length > 0 && (
        <WorkspaceSwitcher workspaces={me.workspaces} currentId={workspaceId} onNavigate={onNavigate} />
      )}
      {workspaceId && (
        <Section>
          <IncidentsLink workspaceId={workspaceId} onNavigate={onNavigate} />
          <ApprovalsLink workspaceId={workspaceId} onNavigate={onNavigate} />
          <Link to="/w/$workspaceId/agents" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <BotIcon /> Agents
          </Link>
          <Link to="/w/$workspaceId/runs" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <ActivityIcon /> Runs
          </Link>
          <Link to="/w/$workspaceId/costs" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <CoinsIcon /> Costs
          </Link>
          <Link to="/w/$workspaceId/budgets" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <WalletIcon /> Budgets
          </Link>
          <Link to="/w/$workspaceId/prices" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <TagIcon /> Model prices
          </Link>
          <Link to="/w/$workspaceId/settings" params={{ workspaceId }} className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <SettingsIcon /> Settings
          </Link>
        </Section>
      )}
      {me.user.role === "owner" && (
        <Section title="Organization">
          <Link to="/org/members" className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <UsersIcon /> People
          </Link>
          <Link to="/org/workspaces/new" className={LINK} activeProps={ACTIVE} onClick={onNavigate}>
            <CirclePlusIcon /> New workspace
          </Link>
        </Section>
      )}
    </nav>
  );
}
