import { CircleUserIcon, MenuIcon } from "lucide-react";
import { lazy, Suspense } from "react";
import type { Me } from "@/api/types";
import { LiveDot } from "@/components/layout/live-dot";
import { Button } from "@/components/ui/button";
import type { LiveState } from "@/live/use-workspace-events";

// The account menu pulls in the dropdown and popper libraries, so it loads after the first paint.
const UserMenu = lazy(() => import("@/components/layout/user-menu").then((m) => ({ default: m.UserMenu })));

export function TopBar({
  me,
  live,
  title,
  onOpenMenu,
}: {
  me: Me;
  live: LiveState;
  title: string | null;
  onOpenMenu: () => void;
}) {
  return (
    <header className="sticky top-0 z-30 flex h-14 items-center gap-3 border-b bg-background/95 px-4 backdrop-blur">
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="md:hidden"
        aria-label="Open navigation"
        onClick={onOpenMenu}
      >
        <MenuIcon />
      </Button>
      <div className="min-w-0 flex-1 truncate text-sm font-medium">{title}</div>
      <LiveDot state={live} />
      <Suspense
        fallback={
          <Button type="button" variant="ghost" size="sm" aria-label="Account menu" disabled>
            <CircleUserIcon />
            <span className="hidden max-w-48 truncate sm:inline">{me.user.email}</span>
          </Button>
        }
      >
        <UserMenu me={me} />
      </Suspense>
    </header>
  );
}
