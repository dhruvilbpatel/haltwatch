import { BanIcon, CheckIcon, ClockIcon, HourglassIcon } from "lucide-react";
import type { Approval, ApprovalStatus } from "@/api/types";
import { Badge } from "@/components/ui/badge";

const LABEL: Record<ApprovalStatus, string> = {
  pending: "Waiting",
  approved: "Approved",
  denied: "Denied",
  expired: "Expired",
};
const ICON = { pending: ClockIcon, approved: CheckIcon, denied: BanIcon, expired: HourglassIcon };

export function ApprovalStatusBadge({ status }: { status: ApprovalStatus }) {
  const Icon = ICON[status];
  return (
    <Badge variant={status === "approved" ? "secondary" : status === "pending" ? "outline" : "destructive"}>
      <Icon aria-hidden className="size-3.5" /> {LABEL[status]}
    </Badge>
  );
}

export function decidedBy(approval: Approval): string {
  if (approval.status === "expired") return "Haltwatch: no answer";
  if (approval.decided_via === "system") return "Haltwatch: agent killed";
  const via = approval.decided_via === "telegram" ? "on Telegram" : "in the dashboard";
  return `${approval.decided_by_email ?? "someone"} ${via}`;
}
