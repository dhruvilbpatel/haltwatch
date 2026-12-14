import { BellIcon, BellOffIcon, CircleAlertIcon, ClockIcon, LayersIcon } from "lucide-react";
import type { Told } from "@/api/types";

const TOLD: Record<Told, { label: string; Icon: typeof BellIcon }> = {
  sent: { label: "Sent", Icon: BellIcon },
  pending: { label: "Pending", Icon: ClockIcon },
  failed: { label: "Failed", Icon: CircleAlertIcon },
  nobody: { label: "Nobody", Icon: BellOffIcon },
  digest: { label: "In digest", Icon: LayersIcon },
};

export function ToldBadge({ told }: { told: Told }) {
  const { label, Icon } = TOLD[told];
  return (
    <span className="inline-flex items-center gap-1 text-sm">
      <Icon aria-hidden className="size-3.5" />
      {label}
    </span>
  );
}
