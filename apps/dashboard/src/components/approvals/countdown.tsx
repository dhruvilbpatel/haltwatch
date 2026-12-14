import { useNow } from "@/lib/use-now";

export function formatCountdown(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(total / 60);
  const seconds = String(total % 60).padStart(2, "0");
  return `${minutes}:${seconds}`;
}

export function Countdown({ expiresAt }: { expiresAt: string }) {
  const now = useNow();
  const left = new Date(expiresAt).getTime() - now;
  const at = new Date(expiresAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return (
    <span title={`Expires at ${at}`}>
      {left > 0 ? `Expires in ${formatCountdown(left)}` : "Expiring…"}
      <span className="sr-only"> (expires at {at})</span>
    </span>
  );
}
