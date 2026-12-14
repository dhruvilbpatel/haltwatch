import { screen, within } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { CostsPage } from "@/pages/costs";
import { makeAgent, makeWorkspace, page, WS } from "../data";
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

const bot = makeAgent({ name: "invoice-bot" });

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-10-09T12:00:00Z"));
});

function serve() {
  const requests: URL[] = [];
  server.use(
    http.get(`/api/workspaces/${WS}`, () =>
      HttpResponse.json(makeWorkspace({ time_zone: "Asia/Kolkata" })),
    ),
    http.get(`/api/workspaces/${WS}/agents`, () => HttpResponse.json(page([bot]))),
    http.get(`/api/workspaces/${WS}/costs`, ({ request }) => {
      requests.push(new URL(request.url));
      return HttpResponse.json({
        currency: "USD",
        time_zone: "Asia/Kolkata",
        rows: [
          { day: "2026-10-09", agent_id: bot.id, cost_usd: "0.00027000", tokens_in: 1000, tokens_out: 200, runs: 3 },
        ],
      });
    }),
  );
  return requests;
}

test("asks for the range in the workspace's days and shows totals", async () => {
  const requests = serve();
  renderPage(<CostsPage workspaceId={WS} range={30} onRangeChange={() => undefined} />);
  const table = await screen.findByRole("table");
  expect(within(table).getByText("invoice-bot")).toBeInTheDocument();
  expect(within(table).getAllByText("$0.00027")).toHaveLength(2); // the agent row and the total
  const url = requests[0]!;
  // 17:30 in Kolkata on 9 Oct: the window is the 30 days ending that day.
  expect(url.searchParams.get("to")).toBe("2026-10-09");
  expect(url.searchParams.get("from")).toBe("2026-09-10");
  expect(url.searchParams.get("group_by")).toBe("agent");
  expect(screen.getByText(/Asia\/Kolkata/)).toBeInTheDocument();
});

test("the range buttons report the new range", async () => {
  serve();
  const onRangeChange = vi.fn();
  const { user } = renderPage(<CostsPage workspaceId={WS} range={30} onRangeChange={onRangeChange} />);
  expect(await screen.findByRole("button", { name: "30 days" })).toHaveAttribute("aria-pressed", "true");
  await user.click(screen.getByRole("button", { name: "7 days" }));
  expect(onRangeChange).toHaveBeenCalledWith(7);
});
