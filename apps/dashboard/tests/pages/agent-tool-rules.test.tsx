import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { Agent, ToolRules } from "@/api/types";
import { AgentPage } from "@/pages/agent";
import { makeAgent, makeRule, makeWorkspace, page, WS } from "../data";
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

function serve(agent: Agent, rules: Partial<ToolRules> = {}, role: "owner" | "viewer" = "owner") {
  const posted: unknown[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace({ role }))),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}`, () => HttpResponse.json(agent)),
    http.get(`/api/workspaces/${WS}/budgets`, () => HttpResponse.json([])),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}/commands`, () =>
      HttpResponse.json(page([])),
    ),
    http.get(`/api/workspaces/${WS}/costs`, () =>
      HttpResponse.json({ currency: "USD", time_zone: "UTC", rows: [] }),
    ),
    http.get(`/api/workspaces/${WS}/runs`, () => HttpResponse.json(page([]))),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}/tool-rules`, () =>
      HttpResponse.json({
        rules: [],
        sdk: true,
        failure_mode: "fail_open",
        owners_linked: 1,
        ...rules,
      }),
    ),
    http.get(`/api/workspaces/${WS}/agents/${agent.id}/tool-names`, () =>
      HttpResponse.json({ names: ["send_email", "send_sms", "read_file"] }),
    ),
    http.post(`/api/workspaces/${WS}/agents/${agent.id}/tool-rules`, async ({ request }) => {
      posted.push(await request.json());
      return HttpResponse.json(makeRule(), { status: 201 });
    }),
  );
  return { posted };
}

test("an owner adds a rule with the picker and sees what it matches", async () => {
  const agent = makeAgent();
  const { posted } = serve(agent);
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  await user.click(await screen.findByRole("button", { name: "Add rule" }));
  const dialog = screen.getByRole("dialog");
  await user.type(within(dialog).getByLabelText("Tool"), "send_*");
  expect(await within(dialog).findByText("Matches: send_email, send_sms")).toBeInTheDocument();
  await user.clear(within(dialog).getByLabelText("Timeout (minutes)"));
  await user.type(within(dialog).getByLabelText("Timeout (minutes)"), "5");
  await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
  await waitFor(() =>
    expect(posted).toEqual([{ pattern: "send_*", action: "approve", timeout_s: 300 }]),
  );
});

test("the card explains OTel-only, fail-open and no-owner cases", async () => {
  const agent = makeAgent({ connection: "otel" });
  serve(agent, { sdk: false, rules: [makeRule()], owners_linked: 0 });
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  expect(
    await screen.findByText(/Rules apply only to agents using the Haltwatch SDK/),
  ).toBeInTheDocument();
  expect(
    screen.getByText(
      "This agent is fail-open: if Haltwatch can't be reached when it starts, its tools run " +
        "unchecked until it reaches Haltwatch and loads these rules. To refuse tool calls until " +
        "then, start the agent with HALTWATCH_FAILURE_MODE=fail_closed.",
    ),
  ).toBeInTheDocument();
  expect(screen.queryByText(/Set it to fail-closed/)).not.toBeInTheDocument();
  expect(screen.getByText(/No owner has Telegram linked/)).toBeInTheDocument();
});

test("viewers see rules without actions", async () => {
  const agent = makeAgent();
  serve(agent, { rules: [makeRule({ pattern: "send_*", action: "deny" })] }, "viewer");
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  expect(await screen.findByText("send_*")).toBeInTheDocument();
  expect(screen.getByText("Deny")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Add rule" })).not.toBeInTheDocument();
});

test("a duplicate pattern shows the server's message", async () => {
  const agent = makeAgent();
  serve(agent);
  server.use(
    http.post(`/api/workspaces/${WS}/agents/${agent.id}/tool-rules`, () =>
      HttpResponse.json(
        {
          error: {
            code: "conflict",
            message: "A rule for this pattern already exists",
            request_id: "r",
          },
        },
        { status: 409 },
      ),
    ),
  );
  const { user } = renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  await user.click(await screen.findByRole("button", { name: "Add rule" }));
  const dialog = screen.getByRole("dialog");
  await user.type(within(dialog).getByLabelText("Tool"), "send_email");
  await user.click(within(dialog).getByRole("button", { name: "Save rule" }));
  expect(
    await within(dialog).findByText("A rule for this pattern already exists"),
  ).toBeInTheDocument();
});

test("the banner links to a waiting approval", async () => {
  const agent = makeAgent({ pending_approvals: 2 });
  serve(agent);
  renderPage(<AgentPage workspaceId={WS} agentId={agent.id} />);
  const link = await screen.findByRole("link", { name: "Review" });
  expect(screen.getByText("2 tool calls are waiting for approval")).toBeInTheDocument();
  expect(link).toHaveAttribute("href", expect.stringContaining(`/w/${WS}/approvals`));
});
