import { QueryClientProvider } from "@tanstack/react-query";
import { RouterProvider, type RouterHistory } from "@tanstack/react-router";
import type { ReactElement } from "react";
import { type AuthHandlers, createQueryClient } from "@/api/query-client";
import { Toaster } from "@/components/ui/sonner";
import { ThemeProvider } from "@/lib/theme";
import { createAppRouter } from "@/router";

/** The whole dashboard: query client, router and providers. Tests pass a memory history. */
export function createDashboard(history?: RouterHistory) {
  const handlers: AuthHandlers = {
    onUnauthorized: () => undefined,
    onPasswordChangeRequired: () => undefined,
  };
  const queryClient = createQueryClient(handlers);
  const router = createAppRouter(queryClient, history);

  handlers.onUnauthorized = () => {
    const { pathname, href } = router.state.location;
    if (pathname === "/login") return;
    // Leave the failing query's callback before clearing the cache it belongs to.
    queueMicrotask(() => {
      queryClient.clear();
      void router.navigate({ to: "/login", search: { next: href }, replace: true });
    });
  };
  handlers.onPasswordChangeRequired = () => {
    if (router.state.location.pathname !== "/change-password") {
      void router.navigate({ to: "/change-password" });
    }
  };

  function Dashboard(): ReactElement {
    return (
      <QueryClientProvider client={queryClient}>
        <ThemeProvider>
          <RouterProvider router={router} />
          <Toaster />
        </ThemeProvider>
      </QueryClientProvider>
    );
  }

  return { queryClient, router, Dashboard };
}
