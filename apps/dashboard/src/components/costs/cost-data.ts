import type { CostRow } from "@/api/types";
import { addDecimals, compareDecimals } from "@/lib/decimal";
import { formatDay } from "@/lib/dates";

export type ChartRow = { day: string; label: string } & Record<string, number | string>;

/** One row per day in `days`; each agent's cost as a number, for plotting only. */
export function buildChartRows(rows: CostRow[], days: string[]): ChartRow[] {
  const byDay = new Map<string, ChartRow>(days.map((day) => [day, { day, label: formatDay(day) }]));
  for (const row of rows) {
    const target = byDay.get(row.day);
    if (!target) continue;
    const key = row.agent_id ?? "unknown";
    const previous = typeof target[key] === "number" ? (target[key] as number) : 0;
    target[key] = previous + Number(row.cost_usd);
  }
  return [...byDay.values()];
}

export interface AgentTotal {
  agentId: string;
  name: string;
  cost: string;
  tokensIn: number;
  tokensOut: number;
  runs: number;
}

export function agentTotals(rows: CostRow[], names: Map<string, string>): AgentTotal[] {
  const grouped = new Map<string, CostRow[]>();
  for (const row of rows) {
    const key = row.agent_id ?? "unknown";
    grouped.set(key, [...(grouped.get(key) ?? []), row]);
  }
  const totals = [...grouped.entries()].map(([agentId, items]) => ({
    agentId,
    name: names.get(agentId) ?? "Unknown agent",
    cost: addDecimals(items.map((item) => item.cost_usd)),
    tokensIn: items.reduce((sum, item) => sum + item.tokens_in, 0),
    tokensOut: items.reduce((sum, item) => sum + item.tokens_out, 0),
    runs: items.reduce((sum, item) => sum + item.runs, 0),
  }));
  return totals.sort((a, b) => compareDecimals(b.cost, a.cost) || a.name.localeCompare(b.name));
}

export function chartSeries(totals: AgentTotal[]): { id: string; name: string }[] {
  return totals.map((total) => ({ id: total.agentId, name: total.name }));
}
