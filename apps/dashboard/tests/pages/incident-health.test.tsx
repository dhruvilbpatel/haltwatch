import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { Incident } from "@/api/types";
import { IncidentPage } from "@/pages/incident";
import { makeAgent, makeIncident, makeRun, makeSpan, makeWorkspace, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const INC = "0190a000-0000-7000-8000-0000000000b1";
const FP = "abcdabcdabcdabcd";

function serve(incident: Incident, details: Record<string, unknown>, agents = [makeAgent()]) {
  const sent: unknown[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page(agents))),
    http.get(`/api/workspaces/${WS}/incidents/${incident.id}`, () =>
      HttpResponse.json({ incident, details, events: [], budget: null, deliveries: [] }),
    ),
    http.post(`/api/workspaces/${WS}/agents/:agentId/commands`, async ({ request }) => {
      sent.push(await request.json());
      return HttpResponse.json({ command: null, changed: true, agent: agents[0] });
    }),
  );
  return { sent };
}

test("a loop incident lists the repeated calls and resumes the agent", async () => {
  const agent = makeAgent({ status: "paused", status_cause: "loop", status_incident_id: INC });
  const run = makeRun({ id: "0190a000-0000-7000-8000-0000000000a1", agent_id: agent.id });
  const incident = makeIncident({
    id: INC,
    type: "loop_detected",
    summary: "Loop: search called 5 times with the same input",
    agent: { id: agent.id, name: agent.name },
    run_id: run.id,
  });
  server.use(
    http.get(`/api/workspaces/${WS}/runs/${run.id}`, () =>
      HttpResponse.json({
        run,
        spans: [
          makeSpan({ kind: "tool", tool_name: "search", tool_input_fp: FP }),
          makeSpan({ kind: "tool", tool_name: "search", tool_input_fp: FP }),
          makeSpan({ kind: "tool", tool_name: "search", tool_input_fp: "ffffffffffffffff" }),
        ],
        spans_truncated: false,
      }),
    ),
  );
  const { sent } = serve(incident, { tool_input_fp: FP, count: 5, threshold: 5 }, [agent]);
  const { user } = renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  const table = await screen.findByRole("table", { name: "Repeated calls" });
  expect(within(table).getAllByRole("row")).toHaveLength(3); // header and two calls
  expect(screen.getByText("Pauses after 5 identical calls")).toBeInTheDocument();
  await user.click(await screen.findByRole("button", { name: "Resume agent" }));
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Resume agent" }));
  await waitFor(() => expect(sent).toHaveLength(1));
  expect(sent[0]).toMatchObject({ type: "resume" });
});

test("a dead incident that resolved itself says so", async () => {
  const incident = makeIncident({
    type: "agent_dead",
    status: "resolved",
    resolution: "auto",
    resolved_at: "2026-10-09T11:30:00Z",
    summary: "invoice-bot stopped sending check-ins",
  });
  serve(incident, { last_seen_at: "2026-10-09T11:00:00Z", dead_after_s: 120 });
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  expect(await screen.findByText(/resolved on its own/)).toBeInTheDocument();
  expect(screen.getByText(/Last check-in/)).toBeInTheDocument();
  expect(
    screen.getByText("The agent stopped checking in for longer than its dead-after time."),
  ).toBeInTheDocument();
});

test("a missed schedule shows when it was due and how many runs were missed", async () => {
  const incident = makeIncident({
    type: "schedule_missed",
    summary: "nightly: scheduled run didn't start (3 runs missed)",
  });
  serve(incident, { due_at: "2026-10-09T02:00:00Z", grace_min: 5, missed_count: 3 });
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  expect(await screen.findByText("Due 2026-10-09 02:00 UTC, 5 min grace")).toBeInTheDocument();
  expect(screen.getByText("3 runs missed")).toBeInTheDocument();
});

function loopSetup(agentOverrides: Parameters<typeof makeAgent>[0], workspace = makeWorkspace()) {
  const agent = makeAgent({ status: "paused", status_cause: "loop", ...agentOverrides });
  const run = makeRun({ id: "0190a000-0000-7000-8000-0000000000a1", agent_id: agent.id });
  const incident = makeIncident({
    id: INC,
    type: "loop_detected",
    agent: { id: agent.id, name: agent.name },
    run_id: run.id,
  });
  server.use(
    http.get(`/api/workspaces/${WS}/runs/${run.id}`, () =>
      HttpResponse.json({ run, spans: [], spans_truncated: false }),
    ),
  );
  serve(incident, { tool_input_fp: FP, count: 5, threshold: 5 }, [agent]);
  server.use(http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(workspace)));
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
}

test("no resume button when a different incident paused the agent", async () => {
  loopSetup({ status_incident_id: "0190a000-0000-7000-8000-0000000000b2" });
  await screen.findByRole("table", { name: "Repeated calls" });
  expect(screen.queryByRole("button", { name: "Resume agent" })).not.toBeInTheDocument();
});

test("a viewer sees no resume button", async () => {
  loopSetup({ status_incident_id: INC }, makeWorkspace({ role: "viewer" }));
  await screen.findByRole("table", { name: "Repeated calls" });
  expect(screen.queryByRole("button", { name: "Resume agent" })).not.toBeInTheDocument();
});

test("a malformed schedule detail does not crash the page", async () => {
  const incident = makeIncident({ type: "schedule_missed", summary: "nightly missed" });
  serve(incident, { due_at: "not a date", missed_count: 1 });
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  expect(await screen.findByText("nightly missed")).toBeInTheDocument();
  expect(screen.queryByText(/min grace|undefined/)).not.toBeInTheDocument();
});

test("a missed schedule without a grace period omits it", async () => {
  const incident = makeIncident({ type: "schedule_missed", summary: "nightly missed" });
  serve(incident, { due_at: "2026-10-09T02:00:00Z" });
  renderPage(<IncidentPage workspaceId={WS} incidentId={incident.id} />);
  expect(await screen.findByText("Due 2026-10-09 02:00 UTC")).toBeInTheDocument();
});
