import { InfoIcon, OctagonXIcon, TriangleAlertIcon } from "lucide-react";
import type { IncidentSeverity } from "@/api/types";
import { Badge } from "@/components/ui/badge";

const SEVERITY = {
  info: { label: "Info", icon: InfoIcon, className: "text-severity-info" },
  warning: { label: "Warning", icon: TriangleAlertIcon, className: "text-severity-warning" },
  critical: { label: "Critical", icon: OctagonXIcon, className: "text-severity-critical" },
} as const;

export function SeverityBadge({ severity }: { severity: IncidentSeverity }) {
  const { label, icon: Icon, className } = SEVERITY[severity];
  return (
    <Badge variant="outline" className="gap-1">
      <Icon aria-hidden className={className} />
      {label}
    </Badge>
  );
}
