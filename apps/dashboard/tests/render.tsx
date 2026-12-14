import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  Outlet,
  RouterContextProvider,
} from "@tanstack/react-router";
import { render } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement, ReactNode } from "react";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ThemeProvider } from "@/lib/theme";

export function createTestQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity, refetchOnWindowFocus: false },
      mutations: { retry: false },
    },
  });
}

function Providers({ client, children }: { client: QueryClient; children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider>
        <TooltipProvider>{children}</TooltipProvider>
      </ThemeProvider>
    </QueryClientProvider>
  );
}

/** Render a page under a memory router whose every path renders `ui`. */
export function renderPage(
  ui: ReactElement,
  options: { path?: string; queryClient?: QueryClient } = {},
) {
  const queryClient = options.queryClient ?? createTestQueryClient();
  const rootRoute = createRootRoute({ component: Outlet });
  const routes = [
    createRoute({ getParentRoute: () => rootRoute, path: "/", component: () => ui }),
    createRoute({ getParentRoute: () => rootRoute, path: "$", component: () => ui }),
  ];
  const router = createRouter({
    routeTree: rootRoute.addChildren(routes),
    history: createMemoryHistory({ initialEntries: [options.path ?? "/"] }),
  });
  router.history.subscribe(() => void router.load());
  void router.load();
  const user = userEvent.setup();
  const result = render(
    <Providers client={queryClient}>
      <RouterContextProvider router={router}>{ui}</RouterContextProvider>
    </Providers>,
  );
  return { ...result, user, router, queryClient };
}

/** Render a component that needs React Query but no router. */
export function renderWithClient(ui: ReactElement, queryClient = createTestQueryClient()) {
  const user = userEvent.setup();
  const result = render(<Providers client={queryClient}>{ui}</Providers>);
  return { ...result, user, queryClient };
}
