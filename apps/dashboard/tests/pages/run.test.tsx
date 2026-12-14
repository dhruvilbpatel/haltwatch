import { screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { RunPage } from "@/pages/run";
import { makeAgent, makeApproval, makeRun, makeSpan, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const agent = makeAgent({ name: "invoice-bot" });
const run = makeRun({
  agent_id: agent.id,
  status: "failed",
  error_summary: "TimeoutError",
  unpriced_spans: 1,
  cost_usd: "0.00007200",
});
const spans = [
  makeSpan({ span_id: "root0000000000aa", name: "invoke_agent invoice-bot" }),
  makeSpan({
    span_id: "chat0000000000aa",
    parent_span_id: "root0000000000aa",
    kind: "model",
    name: "chat gpt-4o-mini",
    model: "gpt-4o-mini",
    provider: "openai",
    tokens_in: 120,
    tokens_out: 30,
    cost_usd: "0.00003600",
    priced: true,
    start_time: "2026-10-09T11:59:01Z",
    duration_ms: 1500,
    attributes: { "gen_ai.usage.cache_read.input_tokens": 40, "gen_ai.operation.name": "chat" },
  }),
  makeSpan({
    span_id: "tool0000000000aa",
    parent_span_id: "root0000000000aa",
    kind: "tool",
    name: "execute_tool lookup_invoice",
    tool_name: "lookup_invoice",
    tool_input_fp: "3f2a9c0d1e2b4a5c",
    status: "error",
    start_time: "2026-10-09T11:59:03Z",
    duration_ms: 200,
    attributes: { "haltwatch.status_message": "TimeoutError" },
  }),
];

function serve(detail: object | Response) {
  server.use(
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([agent]))),
    http.get(`/api/workspaces/${WS}/runs/${run.id}`, () =>
      detail instanceof Response ? detail : HttpResponse.json(detail),
    ),
  );
}

test("shows the run's header, numbers, error and span tree", async () => {
  serve({ run, spans, spans_truncated: false });
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  expect(await screen.findByRole("heading", { name: "invoice-bot" })).toBeInTheDocument();
  expect(screen.getByText("Failed")).toBeInTheDocument();
  expect(screen.getByText("TimeoutError", { selector: "[data-slot=alert-description] *" })).toBeInTheDocument();
  expect(screen.getByText("$0.000072")).toBeInTheDocument();
  expect(screen.getByText("1 model call without a price")).toBeInTheDocument();
  const timeline = screen.getByRole("list", { name: "Span timeline" });
  const items = within(timeline).getAllByRole("listitem");
  expect(items.map((item) => item.querySelector("button[data-span]")?.textContent)).toEqual([
    "invoke_agent invoice-bot",
    "chat gpt-4o-mini",
    "execute_tool lookup_invoice",
  ]);
  expect(screen.queryByText(/first 2,000 spans/)).not.toBeInTheDocument();
});

test("a run Haltwatch stopped says so", async () => {
  const stopped = { ...run, status: "stopped", error_summary: "Killed by owner" };
  serve({ run: stopped, spans, spans_truncated: false });
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  expect(await screen.findByText("Haltwatch stopped the run")).toBeInTheDocument();
  expect(screen.getByText("Killed by owner")).toBeInTheDocument();
  expect(screen.queryByText("The run failed")).not.toBeInTheDocument();
});

test("selecting a span opens its details", async () => {
  serve({ run, spans, spans_truncated: false });
  const { user } = renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  await user.click(await screen.findByRole("button", { name: "chat gpt-4o-mini" }));
  const panel = await screen.findByRole("dialog", { name: "chat gpt-4o-mini" });
  expect(within(panel).getByText("gpt-4o-mini")).toBeInTheDocument();
  expect(within(panel).getByText("Tokens in").nextElementSibling).toHaveTextContent("120");
  expect(within(panel).getByText("Cached input").nextElementSibling).toHaveTextContent("40");
  expect(within(panel).getByText("$0.000036")).toBeInTheDocument();
  expect(within(panel).getByText("gen_ai.operation.name")).toBeInTheDocument();
});

test("a failed tool span shows its error and input fingerprint", async () => {
  serve({ run, spans, spans_truncated: false });
  const { user } = renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  await user.click(await screen.findByRole("button", { name: "execute_tool lookup_invoice" }));
  const panel = await screen.findByRole("dialog", { name: "execute_tool lookup_invoice" });
  expect(within(panel).getByText("Error: TimeoutError")).toBeInTheDocument();
  expect(within(panel).getByText("3f2a9c0d1e2b4a5c")).toBeInTheDocument();
});

test("collapsing a parent hides its children", async () => {
  serve({ run, spans, spans_truncated: false });
  const { user } = renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  await user.click(await screen.findByRole("button", { name: "Collapse invoke_agent invoice-bot" }));
  expect(screen.queryByRole("button", { name: "chat gpt-4o-mini" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Expand invoke_agent invoice-bot" }));
  expect(screen.getByRole("button", { name: "chat gpt-4o-mini" })).toBeInTheDocument();
});

test("a truncated run says so", async () => {
  serve({ run, spans, spans_truncated: true });
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  expect(await screen.findByText(/first 2,000 spans/)).toBeInTheDocument();
});

test("an unknown run is a clear not-found", async () => {
  serve(
    HttpResponse.json(
      { error: { code: "not_found", message: "Run not found", request_id: "r" } },
      { status: 404 },
    ),
  );
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  expect(await screen.findByRole("heading", { name: "Run not found" })).toBeInTheDocument();
});

test("a tool span shows how its approval ended", async () => {
  const approved = makeSpan({
    span_id: "tool1111111111aa",
    parent_span_id: "root0000000000aa",
    kind: "tool",
    name: "execute_tool send_email",
    tool_name: "send_email",
    attributes: {
      "haltwatch.approval.status": "approved",
      "haltwatch.approval.wait_ms": 42000,
      "haltwatch.approval.id": "req-1",
    },
  });
  serve({ run, spans: [...spans, approved], spans_truncated: false });
  const { user } = renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  await user.click(await screen.findByRole("button", { name: "execute_tool send_email" }));
  const panel = await screen.findByRole("dialog", { name: "execute_tool send_email" });
  expect(within(panel).getByRole("link", { name: "Approved after 42 s" })).toHaveAttribute(
    "href",
    expect.stringContaining("/approvals/req-1"),
  );
});

test("a running run says which tool call it is waiting on", async () => {
  const running = { ...run, status: "running", error_summary: null };
  serve({ run: running, spans, spans_truncated: false });
  server.use(
    http.get(`/api/workspaces/${WS}/approvals`, ({ request }) => {
      expect(new URL(request.url).searchParams.get("run_id")).toBe(run.id);
      return HttpResponse.json(page([makeApproval({ run_id: run.id })]));
    }),
  );
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  expect(await screen.findByText("Waiting for approval: send_email")).toBeInTheDocument();
});

test("a framework sub-agent's name is shown next to its spans", async () => {
  const root = makeSpan({
    span_id: "root0000000000bb",
    name: "invoke_agent support-bot",
    attributes: { "gen_ai.agent.name": "support-bot" },
  });
  const billing = makeSpan({
    span_id: "chat0000000000bb",
    parent_span_id: "root0000000000bb",
    kind: "model",
    name: "chat gpt-4o",
    attributes: { "gen_ai.agent.name": "billing" },
  });
  const same = makeSpan({
    span_id: "tool0000000000bb",
    parent_span_id: "root0000000000bb",
    kind: "tool",
    name: "execute_tool lookup_order",
    attributes: { "gen_ai.agent.name": "support-bot" },
  });
  serve({ run, spans: [root, billing, same], spans_truncated: false });
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  const timeline = await screen.findByRole("list", { name: "Span timeline" });
  const [, billingRow, sameRow] = within(timeline).getAllByRole("listitem");
  expect(within(billingRow!).getByTitle("Framework agent")).toHaveTextContent("billing");
  expect(within(sameRow!).queryByTitle("Framework agent")).toBeNull();
});

test("before the root span arrives, no span is marked as a sub-agent", async () => {
  const model = makeSpan({
    span_id: "chat0000000000cc",
    parent_span_id: "root0000000000cc",
    kind: "model",
    name: "chat gpt-4o",
    attributes: { "gen_ai.agent.name": "support-bot" },
  });
  const tool = makeSpan({
    span_id: "tool0000000000cc",
    parent_span_id: "root0000000000cc",
    kind: "tool",
    name: "execute_tool lookup_order",
    attributes: { "gen_ai.agent.name": "support-bot" },
  });
  serve({ run, spans: [model, tool], spans_truncated: false });
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  const timeline = await screen.findByRole("list", { name: "Span timeline" });
  expect(within(timeline).getAllByRole("listitem")).toHaveLength(2);
  expect(within(timeline).queryByTitle("Framework agent")).toBeNull();
});

test("a root span without an agent name marks no span as a sub-agent", async () => {
  const root = makeSpan({ span_id: "root0000000000dd", name: "invoke_agent support-bot" });
  const model = makeSpan({
    span_id: "chat0000000000dd",
    parent_span_id: "root0000000000dd",
    kind: "model",
    name: "chat gpt-4o",
    attributes: { "gen_ai.agent.name": "billing" },
  });
  serve({ run, spans: [root, model], spans_truncated: false });
  renderPage(<RunPage workspaceId={WS} runId={run.id} />);
  const timeline = await screen.findByRole("list", { name: "Span timeline" });
  expect(within(timeline).getAllByRole("listitem")).toHaveLength(2);
  expect(within(timeline).queryByTitle("Framework agent")).toBeNull();
});
