import { Link } from "@tanstack/react-router";
import { LayoutGridIcon } from "lucide-react";
import { EmptyState } from "@/components/common/empty-state";
import { Button } from "@/components/ui/button";

export function NoWorkspacePage({ isOrgOwner }: { isOrgOwner: boolean }) {
  return (
    <EmptyState title="You don't have a workspace yet" icon={<LayoutGridIcon />}>
      {isOrgOwner ? (
        <Button asChild>
          <Link to="/org/workspaces/new">Create a workspace</Link>
        </Button>
      ) : (
        <p>Ask your organization owner to give you access to a workspace.</p>
      )}
    </EmptyState>
  );
}
