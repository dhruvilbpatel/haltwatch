import type { Me } from "@/api/types";
import { Sidebar } from "@/components/layout/sidebar";
import { Sheet, SheetContent, SheetDescription, SheetTitle } from "@/components/ui/sheet";

/** The small-screen navigation drawer. Kept in its own file so the shell loads it only
 * the first time someone opens the menu. */
export function MobileMenu({
  me,
  workspaceId,
  open,
  onOpenChange,
}: {
  me: Me;
  workspaceId: string | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent className="w-72 p-0 sm:max-w-72">
        <SheetTitle className="sr-only">Navigation</SheetTitle>
        <SheetDescription className="sr-only">Workspaces and pages</SheetDescription>
        <Sidebar me={me} workspaceId={workspaceId} onNavigate={() => onOpenChange(false)} />
      </SheetContent>
    </Sheet>
  );
}
