import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { Sidebar } from "@/components/layout/sidebar";
import { IncidentPage } from "@/pages/incident";
import { IncidentsPage } from "@/pages/incidents";
import { makeAgent, makeIncident, makeMe, makeWorkspace, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const bot = makeAgent({ name: "invoice-bot" });

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-10-09T12:00:00Z"));
});

test("the list asks for open and acknowledged incidents by default", async () => {
  const seen: string[] = [];
  const incident = makeIncident({ agent: { id: bot.id, name: "invoice-bot" }, told: "sent" });
  server.use(
    http.get(`/api/workspaces/${WS}/incidents`, ({ request }) => {
      seen.push(new URL(request.url).searchParams.get("status") ?? "");
      return HttpResponse.json(page([incident]));
    }),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([bot]))),
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get(`/api/workspaces/${WS}/alerting`, () =>
      HttpResponse.json({ owners_total: 1, owners_linked: 1, bot_state: "polling", bot_responding: true }),
    ),
  );
  const onFiltersChange = vi.fn();
  const { user } = renderPage(
    <IncidentsPage workspaceId={WS} statusFilter="active" onFiltersChange={onFiltersChange} />,
  );
  const table = await screen.findByRole("table");
  const row = within(table).getAllByRole("row")[1]!;
  expect(within(table).getByRole("columnheader", { name: "Told" })).toBeInTheDocument();
  expect(within(row).getByText("Sent")).toBeInTheDocument();
  expect(within(row).getByText("Critical")).toBeInTheDocument();
  expect(within(row).getByText("Budget exceeded")).toBeInTheDocument();
  expect(within(row).getByText("invoice-bot")).toBeInTheDocument();
  expect(within(row).getByRole("link", { name: incident.summary })).toHaveAttribute(
    "href",
    `/w/${WS}/incidents/${incident.id}`,
  );
  expect(seen).toEqual(["open,acknowledged"]);
  await user.selectOptions(screen.getByLabelText("Status"), "resolved");
  expect(onFiltersChange).toHaveBeenCalledWith({
    statusFilter: "resolved",
    type: undefined,
    agentId: undefined,
  });
});

test("the detail shows the timeline and lets an owner acknowledge and resolve", async () => {
  const incident = makeIncident();
  const posts: { path: string; body: unknown }[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([bot]))),
    http.get(`/api/workspaces/${WS}/incidents/${incident.id}`, () =>
      HttpResponse.json({
        incident,
        details: { rate_per_usd: "88.712", rate_source: "ecb" },
        events: [
          { id: "e1", at: "2026-10-09T11:00:00Z", kind: "opened", actor_type: "system", actor_email: null, message: incident.summary },
          { id: "e2", at: "2026-10-09T11:00:01Z", kind: "action", actor_type: "system", actor_email: null, message: "Paused invoice-bot" },
          { id: "e3", at: "2026-10-09T11:00:04Z", kind: "action", actor_type: "agent", actor_email: null, message: "Agent confirmed" },
        ],
        budget: null,
        deliveries: [],
      }),
    ),
    http.post(`/api/workspaces/${WS}/incidents/${incident.id}/:action`, async ({ request, params }) => {
      posts.push({ path: String(params.action), body: await request.json().catch(() => null) });
      return HttpResponse.json(incident);
    }),
  );
  const { user } = renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  const timeline = await screen.findByRole("list", { name: "What happened" });
  expect(within(timeline).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    expect.stringContaining(incident.summary),
    expect.stringContaining("Paused invoice-bot"),
    expect.stringContaining("Agent confirmed"),
  ]);
  expect(screen.getByText(/1 USD = 88.712 INR/)).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "Acknowledge" }));
  await user.click(screen.getByRole("button", { name: "Resolve" }));
  await user.type(screen.getByLabelText("Note (optional)"), "raised the budget");
  await user.click(screen.getByRole("button", { name: "Resolve incident" }));
  await waitFor(() => {
    expect(posts.map((p) => p.path)).toEqual(["acknowledge", "resolve"]);
    expect(posts[1]!.body).toEqual({ note: "raised the budget" });
  });
});

test("a workspace budget incident links to the agents it paused", async () => {
  const spender = makeAgent({ name: "spender-demo" });
  const incident = makeIncident({ agent: null });
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([bot, spender]))),
    http.get(`/api/workspaces/${WS}/incidents/${incident.id}`, () =>
      HttpResponse.json({ incident, details: { agent_ids: [spender.id] }, events: [], budget: null, deliveries: [] }),
    ),
  );
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  const link = await screen.findByRole("link", { name: "Go to spender-demo" });
  expect(link).toHaveAttribute("href", `/w/${WS}/agents/${spender.id}`);
  expect(screen.queryByRole("link", { name: "Go to invoice-bot" })).not.toBeInTheDocument();
});

test("an incident with its own agent links only to that agent", async () => {
  const incident = makeIncident({ agent: { id: bot.id, name: "invoice-bot" } });
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([bot]))),
    http.get(`/api/workspaces/${WS}/incidents/${incident.id}`, () =>
      HttpResponse.json({ incident, details: { agent_ids: ["other"] }, events: [], budget: null, deliveries: [] }),
    ),
  );
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  expect(await screen.findByRole("link", { name: "Go to invoice-bot" })).toBeInTheDocument();
  expect(screen.getAllByRole("link", { name: /^Go to / })).toHaveLength(1);
});

test("viewers can't acknowledge or resolve", async () => {
  const incident = makeIncident();
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ role: "viewer" }))),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([bot]))),
    http.get(`/api/workspaces/${WS}/incidents/${incident.id}`, () =>
      HttpResponse.json({ incident, details: {}, events: [], budget: null, deliveries: [] }),
    ),
  );
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  await screen.findByRole("heading", { name: incident.summary });
  await waitFor(() => expect(screen.queryByRole("button", { name: "Acknowledge" })).not.toBeInTheDocument());
  expect(screen.queryByRole("button", { name: "Resolve" })).not.toBeInTheDocument();
});

test("the sidebar shows the open incident count as a number", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}/incidents/summary`, () =>
      HttpResponse.json({ open: 2, acknowledged: 1 }),
    ),
  );
  renderPage(<Sidebar me={makeMe()} workspaceId={WS} />);
  const link = await screen.findByRole("link", { name: /Incidents/ });
  expect(await within(link).findByText("2")).toBeInTheDocument();
  expect(within(link).getByText("open incidents")).toHaveClass("sr-only");
});
