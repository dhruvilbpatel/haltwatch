import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { formatMoney } from "@/lib/format";
import type { ChartRow } from "@/components/costs/cost-data";

function money(value: unknown): string {
  return formatMoney(String(value));
}

export function CostChart({
  data,
  series,
}: {
  data: ChartRow[];
  series: { id: string; name: string }[];
}) {
  return (
    <div className="h-72 w-full" aria-label="Daily cost chart" role="img">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
          <CartesianGrid vertical={false} strokeDasharray="3 3" stroke="var(--border)" />
          <XAxis dataKey="label" tickLine={false} axisLine={false} fontSize={12} />
          <YAxis tickFormatter={money} tickLine={false} axisLine={false} width={72} fontSize={12} />
          <Tooltip formatter={money} cursor={{ fill: "var(--muted)" }} />
          {series.length > 1 && <Legend />}
          {series.map((item, index) => (
            <Bar
              key={item.id}
              dataKey={item.id}
              name={item.name}
              stackId="cost"
              fill={`var(--chart-${(index % 8) + 1})`}
            />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
