import type { Budget } from "@/api/types";
import { formatAmount, percentOf } from "@/lib/money";

export function UsageBar({ budget }: { budget: Budget }) {
  if (budget.spent === null) {
    return (
      <span className="text-sm text-muted-foreground">
        Counted within each run
      </span>
    );
  }
  const spent = Math.min(percentOf(budget.spent, budget.limit), 100);
  const reserved = Math.min(
    percentOf(budget.reserved ?? "0", budget.limit),
    100 - spent,
  );
  const label = `${formatAmount(budget.spent, budget.currency)} of ${formatAmount(budget.limit, budget.currency)} · ${budget.percent}%`;
  const reservedText =
    reserved > 0
      ? `, ${formatAmount(budget.reserved, budget.currency)} reserved`
      : "";
  return (
    <div className="grid min-w-44 gap-1">
      <div
        role="img"
        aria-label={`${label}${reservedText}`}
        className="relative h-2 overflow-hidden rounded-full bg-muted"
      >
        <div
          className="absolute inset-y-0 left-0 bg-usage-spent"
          style={{ width: `${spent}%` }}
        />
        <div
          className="bg-reserved-stripes absolute inset-y-0"
          style={{ left: `${spent}%`, width: `${reserved}%` }}
        />
      </div>
      <div className="tabular text-xs text-muted-foreground">{label}</div>
    </div>
  );
}
