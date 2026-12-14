import { useId } from "react";
import type { Agent } from "@/api/types";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { formatRelative } from "@/lib/format";
import { frameworkFor, type Limit } from "@/lib/frameworks";

function LimitRow({ name, limit }: { name: string; limit: Limit }) {
  return (
    <li>
      {`${limit.mark} ${name}: ${limit.text}`}
    </li>
  );
}

/** How the agent connects and what Haltwatch can control for it. Read-only. */
export function ConnectionCard({ agent, now }: { agent: Agent; now: number }) {
  const info = frameworkFor(agent);
  const headingId = useId();
  const version = agent.framework_version ? ` ${agent.framework_version}` : "";
  const sdk = agent.sdk_version ? ` (haltwatch ${agent.sdk_version})` : "";
  const how = agent.connection === "otel" ? "OpenTelemetry" : `SDK · ${info.label}${version}${sdk}`;
  return (
    <Card>
      <CardHeader>
        <CardTitle>Connection</CardTitle>
      </CardHeader>
      <CardContent className="grid gap-4 text-sm">
        <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1">
          <dt className="text-muted-foreground">How it connects</dt>
          <dd>{how}</dd>
          <dt className="text-muted-foreground">Last seen</dt>
          <dd>{formatRelative(agent.last_seen_at, now)}</dd>
        </dl>
        <div className="grid gap-1">
          <h3 id={headingId} className="font-medium">Control limits</h3>
          <ul aria-labelledby={headingId} className="grid gap-1">
            <LimitRow name="Model calls" limit={info.model} />
            <LimitRow name="Tool calls" limit={info.tools} />
            <LimitRow name="Approvals" limit={info.approvals} />
            {info.note && <LimitRow name="Note" limit={{ mark: "!", text: info.note }} />}
          </ul>
          <p className="text-muted-foreground">More in the README's “Framework support” section.</p>
        </div>
      </CardContent>
    </Card>
  );
}
