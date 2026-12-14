import type { LiveState } from "@/live/use-workspace-events";
import { cn } from "@/lib/utils";

const LIVE: Record<Exclude<LiveState, "off">, { label: string; dot: string }> = {
  open: { label: "Live", dot: "bg-live-on" },
  connecting: { label: "Reconnecting…", dot: "bg-live-reconnecting animate-pulse" },
  closed: { label: "Offline", dot: "bg-live-off" },
  gone: { label: "Offline", dot: "bg-live-off" },
};

export function LiveDot({ state }: { state: LiveState }) {
  if (state === "off") return null;
  const { label, dot } = LIVE[state];
  return (
    <span role="status" aria-live="polite" className="flex items-center gap-1.5 text-xs text-muted-foreground">
      <span aria-hidden className={cn("size-2 rounded-full", dot)} />
      {label}
    </span>
  );
}
