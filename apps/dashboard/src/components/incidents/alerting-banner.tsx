import { Link } from "@tanstack/react-router";
import { useAlerting } from "@/api/queries/workspaces";
import { Alert, AlertDescription } from "@/components/ui/alert";

export function AlertingBanner({
  workspaceId,
  canWrite,
}: {
  workspaceId: string;
  canWrite: boolean;
}) {
  const alerting = useAlerting(workspaceId, canWrite);
  if (!canWrite || !alerting.data) return null;
  if (alerting.data.bot_state === "off") {
    return (
      <Alert>
        <AlertDescription>Telegram isn't configured on this server.</AlertDescription>
      </Alert>
    );
  }
  if (alerting.data.owners_linked > 0) return null;
  return (
    <Alert>
      <AlertDescription>
        <span>
          Nobody gets Telegram alerts for this workspace. Link Telegram on your{" "}
          <Link to="/account" className="underline">
            Account page
          </Link>
          .
        </span>
      </AlertDescription>
    </Alert>
  );
}
