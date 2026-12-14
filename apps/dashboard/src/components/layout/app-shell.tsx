import { lazy, type ReactNode, Suspense, useState } from "react";
import type { Me } from "@/api/types";
import { NotFoundPage } from "@/components/common/not-found";
import { OfflineBanner } from "@/components/layout/offline-banner";
import { Sidebar } from "@/components/layout/sidebar";
import { TopBar } from "@/components/layout/top-bar";
import { Skeleton } from "@/components/ui/skeleton";
import { useWorkspaceEvents } from "@/live/use-workspace-events";

const MobileMenu = lazy(() =>
  import("@/components/layout/mobile-menu").then((m) => ({ default: m.MobileMenu })),
);

export function AppShell({
  me,
  workspaceId,
  children,
}: {
  me: Me;
  workspaceId: string | null;
  children: ReactNode;
}) {
  const workspace = me.workspaces.find((w) => w.id === workspaceId);
  const visibleId = workspace ? workspace.id : null;
  const live = useWorkspaceEvents(visibleId);
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuEverOpened, setMenuEverOpened] = useState(false);
  const lost = live === "gone";
  return (
    <div className="flex min-h-svh">
      <aside className="hidden w-60 shrink-0 border-r bg-muted/30 md:block">
        <Sidebar me={me} workspaceId={visibleId} />
      </aside>
      {menuEverOpened && (
        <Suspense fallback={null}>
          <MobileMenu me={me} workspaceId={visibleId} open={menuOpen} onOpenChange={setMenuOpen} />
        </Suspense>
      )}
      <div className="flex min-w-0 flex-1 flex-col">
        <TopBar me={me} live={live} title={workspace?.name ?? null} onOpenMenu={() => {
            setMenuEverOpened(true);
            setMenuOpen(true);
          }} />
        <OfflineBanner />
        <main className="mx-auto w-full max-w-7xl flex-1 p-4 md:p-6">
          <Suspense fallback={<Skeleton className="h-64 w-full" />}>{lost ? <NotFoundPage title="Workspace not found" /> : children}</Suspense>
        </main>
      </div>
    </div>
  );
}
