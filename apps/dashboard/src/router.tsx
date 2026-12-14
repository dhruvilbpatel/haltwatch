import type { QueryClient } from "@tanstack/react-query";
import {
  createRootRouteWithContext,
  createRoute,
  createRouter,
  lazyRouteComponent,
  type ErrorComponentProps,
  Outlet,
  redirect,
  type RouterHistory,
  useNavigate,
  useParams,
} from "@tanstack/react-router";
import { type ReactElement, Suspense, useEffect } from "react";
import { ApiError } from "@/api/client";
import { meQuery, useMe } from "@/api/queries/auth";
import { workspaceQuery } from "@/api/queries/workspaces";
import { INCIDENT_TYPES, type IncidentType, type Me, RUN_STATUSES, type RunStatus } from "@/api/types";
import { NotFoundPage } from "@/components/common/not-found";
import { RouteError } from "@/components/common/route-error";
import { STATUS_FILTERS, type StatusFilter } from "@/components/incidents/labels";
import { AppShell } from "@/components/layout/app-shell";
import { LAST_WORKSPACE_KEY, readStorage, writeStorage } from "@/lib/storage";
import { COST_RANGES, type CostRange, SETTINGS_TABS, type SettingsTab } from "@/lib/routes";

// Pages load on demand through the router's own lazy mechanism, one chunk per page.
const AccountPage = lazyRouteComponent(() => import("@/pages/account"), "AccountPage");
const AgentPage = lazyRouteComponent(() => import("@/pages/agent"), "AgentPage");
const AgentsPage = lazyRouteComponent(() => import("@/pages/agents"), "AgentsPage");
const ChangePasswordPage = lazyRouteComponent(
  () => import("@/pages/change-password"),
  "ChangePasswordPage",
);
const ApprovalsPage = lazyRouteComponent(() => import("@/pages/approvals"), "ApprovalsPage");
const ApprovalPage = lazyRouteComponent(() => import("@/pages/approval"), "ApprovalPage");
const BudgetsPage = lazyRouteComponent(() => import("@/pages/budgets"), "BudgetsPage");
const CostsPage = lazyRouteComponent(() => import("@/pages/costs"), "CostsPage");
const IncidentPage = lazyRouteComponent(() => import("@/pages/incident"), "IncidentPage");
const IncidentsPage = lazyRouteComponent(() => import("@/pages/incidents"), "IncidentsPage");
const LoginPage = lazyRouteComponent(() => import("@/pages/login"), "LoginPage");
const NewWorkspacePage = lazyRouteComponent(
  () => import("@/pages/new-workspace"),
  "NewWorkspacePage",
);
const NoWorkspacePage = lazyRouteComponent(() => import("@/pages/no-workspace"), "NoWorkspacePage");
const OrgMembersPage = lazyRouteComponent(() => import("@/pages/org-members"), "OrgMembersPage");
const PricesPage = lazyRouteComponent(() => import("@/pages/prices"), "PricesPage");
const RunPage = lazyRouteComponent(() => import("@/pages/run"), "RunPage");
const RunsPage = lazyRouteComponent(() => import("@/pages/runs"), "RunsPage");
const SettingsPage = lazyRouteComponent(() => import("@/pages/settings/settings"), "SettingsPage");

export interface RouterContext {
  queryClient: QueryClient;
}

function isRunStatus(value: unknown): value is RunStatus {
  return typeof value === "string" && (RUN_STATUSES as readonly string[]).includes(value);
}

function isCostRange(value: unknown): value is CostRange {
  return (COST_RANGES as readonly number[]).includes(Number(value));
}

function isSettingsTab(value: unknown): value is SettingsTab {
  return typeof value === "string" && (SETTINGS_TABS as readonly string[]).includes(value);
}

export function pickWorkspace(me: Me): string | null {
  const last = readStorage(LAST_WORKSPACE_KEY);
  return me.workspaces.find((w) => w.id === last)?.id ?? me.workspaces[0]?.id ?? null;
}

const rootRoute = createRootRouteWithContext<RouterContext>()({
  component: () => (
    <Suspense fallback={null}>
      <Outlet />
    </Suspense>
  ),
  notFoundComponent: () => <NotFoundPage />,
});

// --- signed out -------------------------------------------------------------------

const loginRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/login",
  validateSearch: (search: Record<string, unknown>): { next?: string } => ({
    next: typeof search.next === "string" ? search.next : undefined,
  }),
  component: LoginRoute,
});

function LoginRoute(): ReactElement {
  const { next } = loginRoute.useSearch();
  return <LoginPage next={next} />;
}

// --- signed in --------------------------------------------------------------------

const authedRoute = createRoute({
  getParentRoute: () => rootRoute,
  id: "authed",
  beforeLoad: async ({ context, location }) => {
    let me: Me;
    try {
      me = await context.queryClient.ensureQueryData(meQuery);
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) {
        throw redirect({ to: "/login", search: { next: location.href } });
      }
      throw error;
    }
    if (me.user.must_change_password && location.pathname !== "/change-password") {
      throw redirect({ to: "/change-password" });
    }
    return { me };
  },
});

const changePasswordRoute = createRoute({
  getParentRoute: () => authedRoute,
  path: "/change-password",
  component: ChangePasswordRoute,
});

function ChangePasswordRoute(): ReactElement {
  const me = useMe();
  return <ChangePasswordPage forced={me.data?.user.must_change_password ?? false} />;
}

const shellRoute = createRoute({
  getParentRoute: () => authedRoute,
  id: "shell",
  component: ShellLayout,
});

function ShellLayout(): ReactElement {
  const context = shellRoute.useRouteContext();
  const me = useMe().data ?? context.me;
  const params = useParams({ strict: false });
  return (
    <AppShell me={me} workspaceId={params.workspaceId ?? null}>
      <Outlet />
    </AppShell>
  );
}

const accountRoute = createRoute({
  getParentRoute: () => shellRoute,
  path: "/account",
  component: AccountPage,
});

const homeRoute = createRoute({
  getParentRoute: () => shellRoute,
  path: "/",
  beforeLoad: ({ context }) => {
    const target = pickWorkspace(context.me);
    if (target) throw redirect({ to: "/w/$workspaceId/agents", params: { workspaceId: target } });
  },
  component: HomeRoute,
});

function HomeRoute(): ReactElement {
  const { me } = homeRoute.useRouteContext();
  return <NoWorkspacePage isOrgOwner={me.user.role === "owner"} />;
}

function requireOrgOwner({ context }: { context: { me: Me } }): void {
  if (context.me.user.role !== "owner") throw redirect({ to: "/" });
}

const orgMembersRoute = createRoute({
  getParentRoute: () => shellRoute,
  path: "/org/members",
  beforeLoad: requireOrgOwner,
  component: OrgMembersPage,
});

const newWorkspaceRoute = createRoute({
  getParentRoute: () => shellRoute,
  path: "/org/workspaces/new",
  beforeLoad: requireOrgOwner,
  component: NewWorkspacePage,
});

// --- one workspace ----------------------------------------------------------------

const workspaceRoute = createRoute({
  getParentRoute: () => shellRoute,
  path: "/w/$workspaceId",
  loader: ({ context, params }) =>
    context.queryClient.ensureQueryData(workspaceQuery(params.workspaceId)),
  errorComponent: WorkspaceError,
  component: WorkspaceLayout,
});

function WorkspaceLayout(): ReactElement {
  const { workspaceId } = workspaceRoute.useParams();
  useEffect(() => {
    writeStorage(LAST_WORKSPACE_KEY, workspaceId);
  }, [workspaceId]);
  return <Outlet />;
}

function WorkspaceError({ error, reset }: ErrorComponentProps): ReactElement {
  if (error instanceof ApiError && error.status === 404) {
    return <NotFoundPage title="Workspace not found" />;
  }
  return <RouteError error={error} reset={reset} />;
}

const workspaceIndexRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "/",
  beforeLoad: ({ params }) => {
    throw redirect({ to: "/w/$workspaceId/agents", params: { workspaceId: params.workspaceId } });
  },
});

const agentsRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "agents",
  component: AgentsRoute,
});

function AgentsRoute(): ReactElement {
  const { workspaceId } = workspaceRoute.useParams();
  return <AgentsPage workspaceId={workspaceId} />;
}

const agentRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "agents/$agentId",
  component: AgentRoute,
});

function AgentRoute(): ReactElement {
  const { workspaceId, agentId } = agentRoute.useParams();
  return <AgentPage workspaceId={workspaceId} agentId={agentId} />;
}

const runsRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "runs",
  validateSearch: (search: Record<string, unknown>): { agent?: string; status?: RunStatus } => ({
    agent: typeof search.agent === "string" ? search.agent : undefined,
    status: isRunStatus(search.status) ? search.status : undefined,
  }),
  component: RunsRoute,
});

function RunsRoute(): ReactElement {
  const { workspaceId } = runsRoute.useParams();
  const { agent, status } = runsRoute.useSearch();
  const navigate = useNavigate({ from: runsRoute.fullPath });
  return (
    <RunsPage
      workspaceId={workspaceId}
      agentId={agent}
      status={status}
      onFiltersChange={(filters) =>
        void navigate({ search: { agent: filters.agentId, status: filters.status } })
      }
    />
  );
}

const runRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "runs/$runId",
  component: RunRoute,
});

function RunRoute(): ReactElement {
  const { workspaceId, runId } = runRoute.useParams();
  return <RunPage workspaceId={workspaceId} runId={runId} />;
}

const costsRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "costs",
  validateSearch: (search: Record<string, unknown>): { range?: CostRange } => ({
    range: isCostRange(search.range) ? (Number(search.range) as CostRange) : undefined,
  }),
  component: CostsRoute,
});

function CostsRoute(): ReactElement {
  const { workspaceId } = costsRoute.useParams();
  const { range } = costsRoute.useSearch();
  const navigate = useNavigate({ from: costsRoute.fullPath });
  return (
    <CostsPage
      workspaceId={workspaceId}
      range={range ?? 30}
      onRangeChange={(next) => void navigate({ search: { range: next }, replace: true })}
    />
  );
}

const budgetsRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "budgets",
  component: BudgetsRoute,
});

function BudgetsRoute(): ReactElement {
  const { workspaceId } = budgetsRoute.useParams();
  return <BudgetsPage workspaceId={workspaceId} />;
}

const approvalsRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "approvals",
  validateSearch: (search: Record<string, unknown>): { tab?: "pending" | "history"; agent?: string } => ({
    tab: search.tab === "history" ? "history" : search.tab === "pending" ? "pending" : undefined,
    agent: typeof search.agent === "string" ? search.agent : undefined,
  }),
  component: ApprovalsRoute,
});

function ApprovalsRoute(): ReactElement {
  const { workspaceId } = approvalsRoute.useParams();
  const { tab, agent } = approvalsRoute.useSearch();
  const navigate = useNavigate({ from: approvalsRoute.fullPath });
  return (
    <ApprovalsPage
      workspaceId={workspaceId}
      tab={tab ?? "pending"}
      agentId={agent}
      onTabChange={(next) => void navigate({ search: { tab: next, agent }, replace: true })}
    />
  );
}

const approvalRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "approvals/$approvalId",
  component: ApprovalRoute,
});

function ApprovalRoute(): ReactElement {
  const { workspaceId, approvalId } = approvalRoute.useParams();
  return <ApprovalPage workspaceId={workspaceId} approvalId={approvalId} />;
}

const incidentsRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "incidents",
  validateSearch: (
    search: Record<string, unknown>,
  ): { status?: StatusFilter; type?: IncidentType; agent?: string } => ({
    status: (STATUS_FILTERS as readonly string[]).includes(String(search.status))
      ? (search.status as StatusFilter)
      : undefined,
    type: (INCIDENT_TYPES as readonly string[]).includes(String(search.type))
      ? (search.type as IncidentType)
      : undefined,
    agent: typeof search.agent === "string" ? search.agent : undefined,
  }),
  component: IncidentsRoute,
});

function IncidentsRoute(): ReactElement {
  const { workspaceId } = incidentsRoute.useParams();
  const { status, type, agent } = incidentsRoute.useSearch();
  const navigate = useNavigate({ from: incidentsRoute.fullPath });
  return (
    <IncidentsPage
      workspaceId={workspaceId}
      statusFilter={status ?? "active"}
      type={type}
      agentId={agent}
      onFiltersChange={(f) =>
        void navigate({
          search: {
            status: f.statusFilter === "active" ? undefined : f.statusFilter,
            type: f.type,
            agent: f.agentId,
          },
        })
      }
    />
  );
}

const incidentRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "incidents/$incidentId",
  component: IncidentRoute,
});

function IncidentRoute(): ReactElement {
  const { workspaceId, incidentId } = incidentRoute.useParams();
  return <IncidentPage workspaceId={workspaceId} incidentId={incidentId} />;
}

const pricesRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "prices",
  component: PricesRoute,
});

function PricesRoute(): ReactElement {
  const { workspaceId } = pricesRoute.useParams();
  return <PricesPage workspaceId={workspaceId} />;
}

const settingsRoute = createRoute({
  getParentRoute: () => workspaceRoute,
  path: "settings",
  validateSearch: (search: Record<string, unknown>): { tab?: SettingsTab } => ({
    tab: isSettingsTab(search.tab) ? search.tab : undefined,
  }),
  component: SettingsRoute,
});

function SettingsRoute(): ReactElement {
  const { workspaceId } = settingsRoute.useParams();
  const { tab } = settingsRoute.useSearch();
  const navigate = useNavigate({ from: settingsRoute.fullPath });
  return (
    <SettingsPage
      workspaceId={workspaceId}
      tab={tab ?? "general"}
      onTabChange={(next) => void navigate({ search: { tab: next }, replace: true })}
    />
  );
}

// --- the tree ---------------------------------------------------------------------

const routeTree = rootRoute.addChildren([
  loginRoute,
  authedRoute.addChildren([
    changePasswordRoute,
    shellRoute.addChildren([
      homeRoute,
      accountRoute,
      orgMembersRoute,
      newWorkspaceRoute,
      workspaceRoute.addChildren([
        workspaceIndexRoute,
        agentsRoute,
        agentRoute,
        runsRoute,
        runRoute,
        costsRoute,
        budgetsRoute,
        incidentsRoute,
        incidentRoute,
        approvalsRoute,
        approvalRoute,
        pricesRoute,
        settingsRoute,
      ]),
    ]),
  ]),
]);

export function createAppRouter(queryClient: QueryClient, history?: RouterHistory) {
  return createRouter({
    routeTree,
    context: { queryClient },
    history,
    defaultPreload: "intent",
    defaultPreloadStaleTime: 0,
    defaultErrorComponent: RouteError,
    defaultNotFoundComponent: () => <NotFoundPage />,
    scrollRestoration: true,
  });
}

declare module "@tanstack/react-router" {
  interface Register {
    router: ReturnType<typeof createAppRouter>;
  }
}
