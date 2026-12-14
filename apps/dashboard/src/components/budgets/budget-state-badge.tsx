import { CircleCheckIcon, OctagonXIcon, TriangleAlertIcon } from "lucide-react";
import type { BudgetState } from "@/api/types";
import { Badge } from "@/components/ui/badge";

const STATE = {
  ok: {
    label: "OK",
    icon: CircleCheckIcon,
    className: "text-status-succeeded",
  },
  soft_alert: {
    label: "Near limit",
    icon: TriangleAlertIcon,
    className: "text-severity-warning",
  },
  exhausted: {
    label: "Exhausted",
    icon: OctagonXIcon,
    className: "text-severity-critical",
  },
} as const;

export function BudgetStateBadge({ state }: { state: BudgetState }) {
  const { label, icon: Icon, className } = STATE[state];
  return (
    <Badge variant="outline" className="gap-1">
      <Icon aria-hidden className={className} />
      {label}
    </Badge>
  );
}
