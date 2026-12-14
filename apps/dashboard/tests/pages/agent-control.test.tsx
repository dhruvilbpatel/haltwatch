import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { Agent } from "@/api/types";
import { AgentPage } from "@/pages/agent";
import { makeAgent, makeBudget, makeCommand, makeWorkspace, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

vi.mock("recharts", async (importOriginal) => {
  const actual = await importOriginal<typeof import("recharts")>();
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactElement }) => (
      <actual.ResponsiveContainer
        width={640}
        height={288}
        initialDimension={{ width: 640, height: 288 }}
      >
        {children}
      </actual.ResponsiveContainer>
    ),
  };
});

function serve(
  agent: Agent,
  options: { role?: "owner" | "viewer"; budgets?: unknown[]; commands?: unknown[] } = {},
) {
  const sent: unknown[] = [];
  const patched: unknown[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () =>
      HttpResponse.json(makeWorkspace({ role: options.role ?? "owner" })),
    ),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}`, () => HttpResponse.json(agent)),
    http.get(`/api/workspaces/${WS}/budgets`, () => HttpResponse.json(options.budgets ?? [])),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}/commands`, () =>
      HttpResponse.json(page(options.commands ?? [])),
    ),
    http.get(`/api/workspaces/${WS}/costs`, () =>
      HttpResponse.json({ currency: "USD", time_zone: "UTC", rows: [] }),
    ),
    http.get(`/api/workspaces/${WS}/runs`, () => HttpResponse.json(page([]))),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}/tool-rules`, () =>
      HttpResponse.json({ rules: [], sdk: true, failure_mode: "fail_open", owners_linked: 1 }),
    ),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}/tool-names`, () =>
      HttpResponse.json({ names: [] }),
    ),
    http.post(`/api/workspaces/${WS}/agents/${agent.id}/commands`, async ({ request }) => {
      sent.push(await request.json());
      return HttpResponse.json({
        command: makeCommand(),
        changed: true,
        agent: { ...agent, status: "paused" },
      });
    }),
    http.patch(`/api/workspaces/${WS}/agents/${agent.id}`, async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      patched.push(body);
      return HttpResponse.json({ ...agent, ...body });
    }),
  );
  return { sent, patched };
}

test("an owner pauses with a reason", async () => {
  const agent = makeAgent({ name: "invoice-bot" });
  const { sent } = serve(agent);
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  await user.click(await screen.findByRole("button", { name: "Pause" }));
  const dialog = screen.getByRole("dialog");
  await user.type(within(dialog).getByLabelText("Reason (optional)"), "checking a loop");
  await user.click(within(dialog).getByRole("button", { name: "Pause agent" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toMatchObject({ type: "pause", reason: "checking a loop" });
  expect((sent[0] as { idempotency_key: string }).idempotency_key).toMatch(/^[0-9a-f-]{36}$/);
});

test("resume warns when a budget is still exhausted", async () => {
  const agent = makeAgent({ status: "paused", status_cause: "budget" });
  serve(agent, { budgets: [makeBudget({ state: "exhausted" })] });
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  expect(await screen.findByText("Paused · budget")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Resume" }));
  expect(await screen.findByText(/paused again at its next model call/)).toBeInTheDocument();
});

test("resume warns when reserved spend fills the budget though settled spend does not", async () => {
  // A lease is refused on spent + reserved >= limit, while state counts settled spend only.
  const agent = makeAgent({ status: "paused", status_cause: "budget" });
  serve(agent, {
    budgets: [makeBudget({ state: "ok", limit: "200.00", spent: "190.00", reserved: "10.0000" })],
  });
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  await user.click(await screen.findByRole("button", { name: "Resume" }));
  expect(await screen.findByText(/paused again at its next model call/)).toBeInTheDocument();
});

test("resume does not warn while the budget has room", async () => {
  const agent = makeAgent({ status: "paused", status_cause: "manual" });
  serve(agent, {
    budgets: [makeBudget({ state: "ok", limit: "200.00", spent: "150.00", reserved: "10.0000" })],
  });
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  await user.click(await screen.findByRole("button", { name: "Resume" }));
  expect(await screen.findByRole("dialog")).toBeInTheDocument();
  expect(screen.queryByText(/paused again at its next model call/)).not.toBeInTheDocument();
});

test("opening resume refetches the budgets", async () => {
  const agent = makeAgent({ status: "paused", status_cause: "budget" });
  serve(agent);
  let fetches = 0;
  server.use(
    http.get(`/api/workspaces/${WS}/budgets`, () => {
      fetches += 1;
      // The cached list has room; by the time the dialog opens the budget is spent.
      return HttpResponse.json([
        fetches === 1 ? makeBudget({ state: "ok", spent: "10.00" }) : makeBudget({ state: "exhausted" }),
      ]);
    }),
  );
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  await user.click(await screen.findByRole("button", { name: "Resume" }));
  expect(await screen.findByText(/paused again at its next model call/)).toBeInTheDocument();
  expect(fetches).toBeGreaterThanOrEqual(2);
});

test("shows whether the agent has confirmed", async () => {
  const waiting = makeAgent({
    status: "paused",
    status_cause: "manual",
    pending_command: { id: "c1", type: "pause", issued_at: "2026-10-09T11:59:00Z" },
  });
  serve(waiting);
  renderPage(<AgentPage workspaceId={WS} agentId={waiting.id} />);
  expect(await screen.findByText("Waiting for the agent to confirm")).toBeInTheDocument();
});

test("watch-only agents explain why there are no controls", async () => {
  const agent = makeAgent({ connection: "otel" });
  serve(agent);
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  expect(await screen.findByText(/can't pause, resume or kill it/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Pause" })).not.toBeInTheDocument();
});

test("viewers see the history but no controls", async () => {
  const agent = makeAgent();
  serve(agent, {
    role: "viewer",
    commands: [makeCommand({ source: "system", issued_by_email: null, reason: "Daily budget exhausted" })],
  });
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  const history = await screen.findByRole("table", { name: "Command history" });
  expect(within(history).getByText("Haltwatch")).toBeInTheDocument();
  expect(within(history).getByText("Daily budget exhausted")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Pause" })).not.toBeInTheDocument();
  expect(screen.getByRole("radio", { name: /Fail open/ })).toBeDisabled();
});

test("an owner switches the failure mode", async () => {
  const agent = makeAgent();
  const { patched } = serve(agent);
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  await user.click(await screen.findByRole("radio", { name: /Fail closed/ }));
  await waitFor(() => expect(patched).toEqual([{ failure_mode: "fail_closed" }]));
});

test("the budgets card shows budgets that apply to this agent", async () => {
  const agent = makeAgent();
  const other = makeAgent();
  serve(agent, {
    budgets: [
      makeBudget(),
      makeBudget({
        scope: { kind: "agent", agent_id: other.id, agent_name: "other", agent_connection: "sdk" },
      }),
    ],
  });
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  const card = await screen.findByRole("region", { name: "Budgets" });
  await waitFor(() => expect(within(card).getAllByRole("img")).toHaveLength(1));
});

test("a loop pause says why and links to the incident", async () => {
  const incidentId = "0190a000-0000-7000-8000-00000000c0de";
  const agent = makeAgent({
    status: "paused",
    status_cause: "loop",
    status_incident_id: incidentId,
    health: "healthy",
  });
  serve(agent);
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  expect(await screen.findByText("Paused · loop")).toBeInTheDocument();
  expect(screen.getByText("Paused: loop detected")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "See the incident" })).toHaveAttribute(
    "href",
    `/w/${WS}/incidents/${incidentId}`,
  );
  expect(screen.getByText("Healthy")).toBeInTheDocument();
});

test("the agent page shows the friendly framework label and mounts the connection card", async () => {
  const agent = makeAgent({ framework: "openai-agents", framework_version: "0.23.1" });
  serve(agent);
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  expect(await screen.findByText("· OpenAI Agents SDK")).toBeInTheDocument();
  expect(screen.getByRole("list", { name: "Control limits" })).toBeInTheDocument();
  expect(screen.getByText("SDK · OpenAI Agents SDK 0.23.1")).toBeInTheDocument();
});
