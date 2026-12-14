import { screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { AgentPage } from "@/pages/agent";
import { AgentsPage } from "@/pages/agents";
import { makeAgent, makeRun, makeWorkspace, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

// jsdom has no layout, so Recharts would warn about a zero-size container.
vi.mock("recharts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("recharts")>();
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactElement }) => (
      <actual.ResponsiveContainer width={640} height={288} initialDimension={{ width: 640, height: 288 }}>
        {children}
      </actual.ResponsiveContainer>
    ),
  };
});

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-10-09T12:00:05Z"));
});

const busy = makeAgent({ name: "busy-bot", running_runs: 2, connection: "sdk" });
const idle = makeAgent({ name: "idle-bot", last_seen_at: "2026-10-09T11:00:00Z", connection: "otel" });
const quiet = makeAgent({ name: "quiet-bot", last_seen_at: "2026-10-01T00:00:00Z", status: "paused" });

function serve(agents = [busy, idle, quiet], role: "owner" | "viewer" = "owner") {
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ role }))),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page(agents))),
  );
}

test("lists agents by name with live state, connection and today's numbers", async () => {
  serve();
  renderPage(<AgentsPage workspaceId={WS} />);
  const table = await screen.findByRole("table");
  const rows = within(table).getAllByRole("row").slice(1);
  expect(rows.map((row) => within(row).getAllByRole("cell")[0]!.textContent)).toEqual([
    "busy-bot",
    "idle-bot",
    "quiet-bot",
  ]);
  expect(within(rows[0]!).getByText("Running")).toBeInTheDocument();
  expect(within(rows[0]!).getByText("SDK")).toBeInTheDocument();
  expect(within(rows[1]!).getByText("Idle")).toBeInTheDocument();
  expect(within(rows[1]!).getByText("OTel")).toBeInTheDocument();
  expect(within(rows[1]!).getByText("1 h ago")).toBeInTheDocument();
  expect(within(rows[2]!).getByText("Quiet")).toBeInTheDocument();
  expect(within(rows[2]!).getByText("Paused")).toBeInTheDocument();
  expect(within(rows[0]!).getByText("$0.00027")).toBeInTheDocument();
  expect(within(rows[0]!).getByRole("link", { name: "busy-bot" })).toHaveAttribute(
    "href",
    `/w/${WS}/agents/${busy.id}`,
  );
});

test("an empty workspace shows how to connect, with a key link for owners", async () => {
  serve([], "owner");
  renderPage(<AgentsPage workspaceId={WS} />);
  expect(await screen.findByText("Connect your first agent")).toBeInTheDocument();
  expect(screen.getByText(/haltwatch.init\(agent="my-agent"\)/)).toBeInTheDocument();
  // The link appears once the workspace (and so the role) has loaded.
  expect(await screen.findByRole("link", { name: "Create an API key" })).toHaveAttribute(
    "href",
    `/w/${WS}/settings?tab=keys`,
  );
});

test("viewers are told to ask an owner for a key", async () => {
  serve([], "viewer");
  renderPage(<AgentsPage workspaceId={WS} />);
  expect(await screen.findByText("Ask a workspace owner for an API key.")).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Create an API key" })).not.toBeInTheDocument();
});

test("the agent page shows its numbers, its chart window and only its runs", async () => {
  const requests: URL[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ time_zone: "UTC" }))),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([busy]))),
    http.get(`/api/workspaces/${WS}/agents/${busy.id}`, () => HttpResponse.json(busy)),
    http.get(`/api/workspaces/${WS}/agents/${busy.id}/tool-rules`, () =>
      HttpResponse.json({ rules: [], sdk: true, failure_mode: "fail_open", owners_linked: 1 }),
    ),
    http.get(`/api/workspaces/${WS}/agents/${busy.id}/tool-names`, () =>
      HttpResponse.json({ names: [] }),
    ),
    http.get(`/api/workspaces/${WS}/runs`, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json(page([makeRun({ agent_id: busy.id })]));
    }),
    http.get(`/api/workspaces/${WS}/costs`, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json({ currency: "USD", time_zone: "UTC", rows: [] });
    }),
  );
  renderPage(<AgentPage workspaceId={WS} agentId={busy.id} />);
  expect(await screen.findByRole("heading", { name: "busy-bot" })).toBeInTheDocument();
  expect(screen.getByText("Running now").nextElementSibling).toHaveTextContent("2");
  await screen.findByRole("table");
  const runs = requests.find((url) => url.pathname.endsWith("/runs"))!;
  expect(runs.searchParams.get("agent_id")).toBe(busy.id);
  const costs = requests.find((url) => url.pathname.endsWith("/costs"))!;
  expect(costs.searchParams.get("from")).toBe("2026-09-26");
  expect(costs.searchParams.get("to")).toBe("2026-10-09");
  expect(screen.getByRole("link", { name: "Open in runs" })).toHaveAttribute(
    "href",
    `/w/${WS}/runs?agent=${busy.id}`,
  );
});

test("an unknown agent is a clear not-found", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get(`/api/workspaces/${WS}/agents/nope`, () =>
      HttpResponse.json(
        { error: { code: "not_found", message: "Agent not found", request_id: "r" } },
        { status: 404 },
      ),
    ),
  );
  renderPage(<AgentPage workspaceId={WS} agentId="nope" />);
  expect(await screen.findByRole("heading", { name: "Agent not found" })).toBeInTheDocument();
});

test("the framework column shows a friendly label with the version on hover", async () => {
  serve([makeAgent({ name: "lg-bot", framework: "langgraph", framework_version: "1.2.14" })]);
  renderPage(<AgentsPage workspaceId={WS} />);
  const cell = await screen.findByText("LangChain / LangGraph");
  expect(cell.closest("td")).toHaveAttribute("title", "1.2.14");
});
