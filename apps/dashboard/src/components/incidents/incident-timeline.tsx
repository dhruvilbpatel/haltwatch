import type { IncidentEvent } from "@/api/types";
import { formatDateTime } from "@/lib/format";

function actor(event: IncidentEvent): string {
  if (event.actor_type === "user") return event.actor_email ?? "Someone";
  return event.actor_type === "agent" ? "The agent" : "Haltwatch";
}

export function IncidentTimeline({ events }: { events: IncidentEvent[] }) {
  return (
    <ol aria-label="What happened" className="grid gap-3 border-l pl-4">
      {events.map((event) => (
        <li key={event.id} className="grid gap-0.5">
          <span className="text-xs text-muted-foreground">
            <time dateTime={event.at}>{formatDateTime(event.at)}</time> · {actor(event)}
          </span>
          <span className="text-sm">{event.message}</span>
        </li>
      ))}
    </ol>
  );
}
