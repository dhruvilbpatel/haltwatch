import { useOnline } from "@/live/use-online";

export function OfflineBanner() {
  if (useOnline()) return null;
  return (
    <div role="status" className="border-b bg-muted px-4 py-2 text-sm">
      You're offline. The dashboard catches up when the connection is back.
    </div>
  );
}
