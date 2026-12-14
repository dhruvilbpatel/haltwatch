import { Link } from "@tanstack/react-router";
import { HandIcon } from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";

export function ApprovalsBanner({
  workspaceId,
  agentId,
  count,
}: {
  workspaceId: string;
  agentId: string;
  count: number;
}) {
  if (count <= 0) return null;
  return (
    <Alert>
      <HandIcon aria-hidden />
      <AlertDescription className="flex flex-wrap items-center justify-between gap-2">
        <span>
          {count === 1 ? "1 tool call is waiting for approval" : `${count} tool calls are waiting for approval`}
        </span>
        <Button asChild size="sm" variant="outline">
          <Link to="/w/$workspaceId/approvals" params={{ workspaceId }} search={{ agent: agentId }}>
            Review
          </Link>
        </Button>
      </AlertDescription>
    </Alert>
  );
}
