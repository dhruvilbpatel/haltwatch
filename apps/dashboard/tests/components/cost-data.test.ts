import { agentTotals, buildChartRows, chartSeries } from "@/components/costs/cost-data";
import type { CostRow } from "@/api/types";

const rows: CostRow[] = [
  { day: "2026-10-08", agent_id: "a", cost_usd: "0.10000000", tokens_in: 10, tokens_out: 1, runs: 1 },
  { day: "2026-10-09", agent_id: "a", cost_usd: "0.20000000", tokens_in: 20, tokens_out: 2, runs: 2 },
  { day: "2026-10-09", agent_id: "b", cost_usd: "0E-8", tokens_in: 5, tokens_out: 0, runs: 1 },
];
const names = new Map([
  ["a", "invoice-bot"],
  ["b", "support-bot"],
]);

test("chart rows cover every day, with zeros for quiet days", () => {
  const data = buildChartRows(rows, ["2026-10-07", "2026-10-08", "2026-10-09"]);
  expect(data).toEqual([
    { day: "2026-10-07", label: "Oct 7" },
    { day: "2026-10-08", label: "Oct 8", a: 0.1 },
    { day: "2026-10-09", label: "Oct 9", a: 0.2, b: 0 },
  ]);
});

test("totals are exact decimal strings, most expensive first", () => {
  const totals = agentTotals(rows, names);
  expect(totals).toEqual([
    { agentId: "a", name: "invoice-bot", cost: "0.3", tokensIn: 30, tokensOut: 3, runs: 3 },
    { agentId: "b", name: "support-bot", cost: "0", tokensIn: 5, tokensOut: 0, runs: 1 },
  ]);
  expect(chartSeries(totals)).toEqual([
    { id: "a", name: "invoice-bot" },
    { id: "b", name: "support-bot" },
  ]);
});

test("unknown agents get a placeholder name", () => {
  const [total] = agentTotals([rows[0]!], new Map());
  expect(total!.name).toBe("Unknown agent");
});

test("rows without an agent are plotted under unknown, so bars match the table total", () => {
  const withNull: CostRow[] = [
    ...rows,
    { day: "2026-10-09", agent_id: null, cost_usd: "0.50000000", tokens_in: 1, tokens_out: 1, runs: 1 },
  ];
  const [, , last] = buildChartRows(withNull, ["2026-10-07", "2026-10-08", "2026-10-09"]);
  expect(last).toEqual({ day: "2026-10-09", label: "Oct 9", a: 0.2, b: 0, unknown: 0.5 });
  const plotted = Object.entries(last!)
    .filter(([key]) => key !== "day" && key !== "label")
    .reduce((sum, [, value]) => sum + (value as number), 0);
  const totals = agentTotals(withNull, names);
  expect(totals.map((t) => t.agentId)).toContain("unknown");
  expect(plotted).toBeCloseTo(0.7);
});

test("two rows for the same agent and day accumulate", () => {
  const twice: CostRow[] = [
    { day: "2026-10-09", agent_id: "a", cost_usd: "0.25000000", tokens_in: 1, tokens_out: 1, runs: 1 },
    { day: "2026-10-09", agent_id: "a", cost_usd: "0.50000000", tokens_in: 1, tokens_out: 1, runs: 1 },
  ];
  expect(buildChartRows(twice, ["2026-10-09"])).toEqual([{ day: "2026-10-09", label: "Oct 9", a: 0.75 }]);
});
