import { screen, waitFor, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { runDuration } from "@/components/runs/runs-table";
import { RunsPage } from "@/pages/runs";
import { makeAgent, makeRun, page, WS } from "../data";
import { server } from "../msw";
import { renderPage } from "../render";

const bot = makeAgent({ name: "invoice-bot" });
const other = makeAgent({ name: "support-bot" });

function serve(runsByCursor: Record<string, ReturnType<typeof page>>) {
  const requests: URL[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([bot, other]))),
    http.get(`/api/workspaces/${WS}/runs`, ({ request }) => {
      const url = new URL(request.url);
      requests.push(url);
      return HttpResponse.json(runsByCursor[url.searchParams.get("cursor") ?? ""] ?? page([]));
    }),
  );
  return requests;
}

test("lists runs with agent, status, numbers and an unpriced warning", async () => {
  serve({
    "": page([
      makeRun({ agent_id: bot.id, status: "failed", cost_usd: "0.00027000", unpriced_spans: 2 }),
      makeRun({ agent_id: other.id, status: "succeeded", tokens_in: 12_345, tokens_out: 678 }),
    ]),
  });
  renderPage(<RunsPage workspaceId={WS} onFiltersChange={() => undefined} />);
  await screen.findByText("invoice-bot", { selector: "td" }); // agent names have loaded
  const rows = screen.getAllByRole("row");
  expect(rows).toHaveLength(3); // header + 2
  const first = within(rows[1]!);
  expect(first.getByText("invoice-bot")).toBeInTheDocument();
  expect(first.getByText("Failed")).toBeInTheDocument();
  expect(first.getByText("$0.00027")).toBeInTheDocument();
  expect(first.getByLabelText("2 model calls without a price")).toBeInTheDocument();
  expect(within(rows[2]!).getByText("12.3k / 678")).toBeInTheDocument();
  expect(first.getByRole("link")).toHaveAttribute("href", expect.stringMatching(`/w/${WS}/runs/`));
});

test("filters go to the URL handler and to the request", async () => {
  const requests = serve({ "": page([makeRun({ agent_id: bot.id })]) });
  const onFiltersChange = vi.fn();
  const { user } = renderPage(
    <RunsPage workspaceId={WS} agentId={bot.id} status="failed" onFiltersChange={onFiltersChange} />,
  );
  await screen.findByText("invoice-bot", { selector: "td" });
  expect(requests[0]!.searchParams.get("agent_id")).toBe(bot.id);
  expect(requests[0]!.searchParams.get("status")).toBe("failed");
  await user.selectOptions(screen.getByLabelText("Status"), "");
  expect(onFiltersChange).toHaveBeenCalledWith({ agentId: bot.id, status: undefined });
  await user.selectOptions(screen.getByLabelText("Agent"), other.id);
  expect(onFiltersChange).toHaveBeenCalledWith({ agentId: other.id, status: "failed" });
});

test("load more follows the cursor", async () => {
  const requests = serve({
    "": page([makeRun({ agent_id: bot.id })], "cursor-2"),
    "cursor-2": page([makeRun({ agent_id: other.id })]),
  });
  const { user } = renderPage(<RunsPage workspaceId={WS} onFiltersChange={() => undefined} />);
  await user.click(await screen.findByRole("button", { name: "Load more" }));
  await screen.findByText("support-bot", { selector: "td" });
  expect(requests.map((url) => url.searchParams.get("cursor"))).toEqual([null, "cursor-2"]);
  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument(),
  );
});

test("an empty workspace says so", async () => {
  serve({ "": page([]) });
  renderPage(<RunsPage workspaceId={WS} onFiltersChange={() => undefined} />);
  expect(await screen.findByText("No runs yet")).toBeInTheDocument();
});

test("a running run's duration counts up from its start", () => {
  const now = Date.parse("2026-10-09T12:00:30Z");
  const running = makeRun({ status: "running", started_at: "2026-10-09T12:00:00Z", duration_ms: null });
  expect(runDuration(running, now)).toBe(30_000);
  expect(runDuration(makeRun({ duration_ms: 1234 }), now)).toBe(1234);
});
