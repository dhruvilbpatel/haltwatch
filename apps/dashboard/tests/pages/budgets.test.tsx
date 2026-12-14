import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { BudgetsPage } from "@/pages/budgets";
import { makeAgent, makeBudget, makeWorkspace, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const bot = makeAgent({ name: "invoice-bot", connection: "sdk" });
const watcher = makeAgent({ name: "otel-bot", connection: "otel" });

function serve(budgets = [makeBudget()], role: "owner" | "viewer" = "owner") {
  const posted: unknown[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () =>
      HttpResponse.json(makeWorkspace({ role, time_zone: "Asia/Kolkata" })),
    ),
    http.get(`/api/workspaces/${WS}/budgets`, () => HttpResponse.json(budgets)),
    http.get(`/api/workspaces/${WS}/agents`, () =>
      HttpResponse.json({ items: [bot, watcher], next_cursor: null }),
    ),
    http.post(`/api/workspaces/${WS}/budgets`, async ({ request }) => {
      posted.push(await request.json());
      return HttpResponse.json(makeBudget(), { status: 201 });
    }),
  );
  return posted;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-10-10T13:30:00Z"));
});

test("shows usage with the numbers in text, the state and when it resets", async () => {
  serve([
    makeBudget(),
    makeBudget({
      scope: {
        kind: "agent",
        agent_id: bot.id,
        agent_name: "invoice-bot",
        agent_connection: "sdk",
      },
      period: "run",
      action_on_exceed: "stop_run",
      spent: null,
      reserved: null,
      percent: null,
      period_start: null,
      period_end: null,
    }),
  ]);
  renderPage(<BudgetsPage workspaceId={WS} />);
  const workspaceTable = await screen.findByRole("table", {
    name: "Workspace budgets",
  });
  expect(
    within(workspaceTable).getByText("₹152.30 of ₹200.00 · 76.2%"),
  ).toBeInTheDocument();
  expect(within(workspaceTable).getByText("OK")).toBeInTheDocument();
  expect(within(workspaceTable).getByText(/Resets in 5 h/)).toBeInTheDocument();
  const agentTable = screen.getByRole("table", { name: "Agent budgets" });
  expect(within(agentTable).getByText("invoice-bot")).toBeInTheDocument();
  expect(within(agentTable).getByText("Stop the run")).toBeInTheDocument();
  expect(within(agentTable).getByText("Per run")).toBeInTheDocument();
});

test("the dialog offers only the actions valid for the period", async () => {
  const posted = serve([]);
  const { user } = renderPage(<BudgetsPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Add budget" }));
  const action = screen.getByLabelText("When it runs out");
  expect(
    within(action)
      .getAllByRole("option")
      .map((o) => o.textContent),
  ).toEqual(["Pause the agent", "Kill the agent", "Alert only"]);
  await user.selectOptions(screen.getByLabelText("Period"), "run");
  expect(
    within(action)
      .getAllByRole("option")
      .map((o) => o.textContent),
  ).toEqual(["Stop the run", "Alert only"]);
  await user.selectOptions(screen.getByLabelText("Applies to"), watcher.id);
  expect(
    screen.getByText(/OpenTelemetry only, so its budgets can only alert/),
  ).toBeInTheDocument();
  await user.selectOptions(screen.getByLabelText("Applies to"), bot.id);
  await user.type(screen.getByLabelText("Limit (INR)"), "5");
  await user.click(screen.getByRole("button", { name: "Save budget" }));
  await waitFor(() =>
    expect(posted).toEqual([
      {
        agent_id: bot.id,
        period: "run",
        limit: "5",
        soft_alert_pct: 80,
        action_on_exceed: "stop_run",
      },
    ]),
  );
});

test("a bad limit is a field error", async () => {
  serve([]);
  const { user } = renderPage(<BudgetsPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: "Add budget" }));
  await user.type(screen.getByLabelText("Limit (INR)"), "0");
  await user.click(screen.getByRole("button", { name: "Save budget" }));
  expect(
    await screen.findByText("Enter an amount above zero, like 200 or 49.50"),
  ).toBeInTheDocument();
});

test("viewers see budgets but no controls", async () => {
  serve([makeBudget()], "viewer");
  renderPage(<BudgetsPage workspaceId={WS} />);
  await screen.findByRole("table", { name: "Workspace budgets" });
  expect(
    screen.queryByRole("button", { name: "Add budget" }),
  ).not.toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: /Edit/ }),
  ).not.toBeInTheDocument();
});

test("empty state explains budgets", async () => {
  serve([]);
  renderPage(<BudgetsPage workspaceId={WS} />);
  expect(await screen.findByText("No budgets yet")).toBeInTheDocument();
});

test("editing sends only the editable fields and closes the dialog", async () => {
  const budget = makeBudget();
  serve([budget]);
  const patched: unknown[] = [];
  server.use(
    http.patch(`/api/workspaces/${WS}/budgets/${budget.id}`, async ({ request }) => {
      patched.push(await request.json());
      return HttpResponse.json(budget);
    }),
  );
  const { user } = renderPage(<BudgetsPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: /Edit the daily budget/ }));
  const limit = screen.getByLabelText("Limit (INR)");
  await user.clear(limit);
  await user.type(limit, "250");
  await user.click(screen.getByRole("button", { name: "Save budget" }));
  await waitFor(() =>
    expect(patched).toEqual([{ limit: "250", soft_alert_pct: 80, action_on_exceed: "pause" }]),
  );
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
});

test("deleting asks first, then calls DELETE", async () => {
  const budget = makeBudget();
  serve([budget]);
  let deleted = 0;
  server.use(
    http.delete(`/api/workspaces/${WS}/budgets/${budget.id}`, () => {
      deleted += 1;
      return new HttpResponse(null, { status: 204 });
    }),
  );
  const { user } = renderPage(<BudgetsPage workspaceId={WS} />);
  await user.click(await screen.findByRole("button", { name: /Delete the daily budget/ }));
  expect(deleted).toBe(0);
  await user.click(screen.getByRole("button", { name: "Delete budget" }));
  await waitFor(() => expect(deleted).toBe(1));
});
