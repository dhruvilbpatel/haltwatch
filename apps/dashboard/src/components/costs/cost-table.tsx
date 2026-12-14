import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { AgentTotal } from "@/components/costs/cost-data";
import { addDecimals } from "@/lib/decimal";
import { formatMoney, formatTokens } from "@/lib/format";

export function CostTable({ totals }: { totals: AgentTotal[] }) {
  const sum = (pick: (t: AgentTotal) => number) => totals.reduce((s, t) => s + pick(t), 0);
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Agent</TableHead>
          <TableHead className="text-right">Runs</TableHead>
          <TableHead className="text-right">Tokens in</TableHead>
          <TableHead className="text-right">Tokens out</TableHead>
          <TableHead className="text-right">Cost</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {totals.map((total) => (
          <TableRow key={total.agentId}>
            <TableCell>{total.name}</TableCell>
            <TableCell className="tabular text-right">{total.runs}</TableCell>
            <TableCell className="tabular text-right">{formatTokens(total.tokensIn)}</TableCell>
            <TableCell className="tabular text-right">{formatTokens(total.tokensOut)}</TableCell>
            <TableCell className="tabular text-right">{formatMoney(total.cost)}</TableCell>
          </TableRow>
        ))}
        <TableRow className="font-medium">
          <TableCell>Total</TableCell>
          <TableCell className="tabular text-right">{sum((t) => t.runs)}</TableCell>
          <TableCell className="tabular text-right">{formatTokens(sum((t) => t.tokensIn))}</TableCell>
          <TableCell className="tabular text-right">{formatTokens(sum((t) => t.tokensOut))}</TableCell>
          <TableCell className="tabular text-right">
            {formatMoney(addDecimals(totals.map((t) => t.cost)))}
          </TableCell>
        </TableRow>
      </TableBody>
    </Table>
  );
}
