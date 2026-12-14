import { QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { keys } from "@/api/keys";
import { RECONNECT_DELAY_MS, useWorkspaceEvents } from "@/live/use-workspace-events";
import { makeWorkspace, WS, WS2 } from "../data";
import { server } from "../msw";
import { createTestQueryClient } from "../render";
import { FakeEventSource } from "./fake-event-source";

function setup(initial: string | null = WS) {
  FakeEventSource.reset();
  vi.stubGlobal("EventSource", FakeEventSource);
  const queryClient = createTestQueryClient();
  const invalidate = vi.spyOn(queryClient, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  const hook = renderHook(({ ws }) => useWorkspaceEvents(ws), {
    wrapper,
    initialProps: { ws: initial },
  });
  const invalidatedKeys = () => invalidate.mock.calls.map(([filters]) => filters?.queryKey);
  return { hook, invalidate, invalidatedKeys };
}

test("connects to the workspace stream and reports its state", () => {
  const { hook } = setup();
  const source = FakeEventSource.latest();
  expect(source.url).toBe(`/api/workspaces/${WS}/events`);
  expect(hook.result.current).toBe("connecting");
  act(() => source.open());
  expect(hook.result.current).toBe("open");
});

test("a changes event refreshes exactly what changed", () => {
  const { invalidatedKeys } = setup();
  const source = FakeEventSource.latest();
  act(() => source.open());
  act(() => source.emit("changes", { agents: ["a1"], runs: ["r1", "r2"] }));
  expect(invalidatedKeys()).toEqual([
    keys.agents(WS),
    keys.agent(WS, "a1"),
    keys.commands(WS, "a1"),
    keys.toolRules(WS, "a1"),
    keys.runsAll(WS),
    keys.run(WS, "r1"),
    keys.run(WS, "r2"),
    keys.costsAll(WS),
  ]);
});

test("all and resync refresh the whole workspace", () => {
  const { invalidatedKeys } = setup();
  const source = FakeEventSource.latest();
  act(() => source.emit("changes", { all: true }));
  act(() => source.emit("resync", {}));
  expect(invalidatedKeys()).toEqual([keys.workspace(WS), keys.workspace(WS)]);
});

test("garbage events are ignored", () => {
  const { invalidate } = setup();
  const source = FakeEventSource.latest();
  const event = new MessageEvent("changes", { data: "not json" });
  act(() => {
    // Reach the listener the way the browser would, with unparseable data.
    (source as unknown as { listeners: Map<string, ((e: MessageEvent) => void)[]> }).listeners
      .get("changes")
      ?.forEach((listener) => listener(event));
  });
  expect(invalidate).not.toHaveBeenCalled();
});

test("reconnecting after an error refreshes everything once", () => {
  const { hook, invalidatedKeys } = setup();
  const source = FakeEventSource.latest();
  act(() => source.open());
  act(() => source.fail({ closed: false }));
  expect(hook.result.current).toBe("connecting");
  act(() => source.open());
  expect(hook.result.current).toBe("open");
  expect(invalidatedKeys()).toEqual([keys.workspace(WS)]);
});

test("a closed stream retries after a delay when the workspace is still reachable", async () => {
  server.use(http.get(`/api/workspaces/${WS}`, () => HttpResponse.json(makeWorkspace())));
  const { hook } = setup();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const first = FakeEventSource.latest();
  act(() => first.fail({ closed: true }));
  expect(hook.result.current).toBe("closed");
  expect(first.closed).toBe(true);
  await act(async () => {
    await vi.waitFor(() => expect(vi.getTimerCount()).toBeGreaterThan(0));
    vi.advanceTimersByTime(RECONNECT_DELAY_MS);
  });
  expect(FakeEventSource.instances).toHaveLength(2);
  expect(hook.result.current).toBe("connecting");
});

test("a 404 from the workspace stops retrying, says so and refreshes who we are", async () => {
  server.use(
    http.get(`/api/workspaces/${WS}`, () =>
      HttpResponse.json(
        { error: { code: "not_found", message: "Workspace not found", request_id: "r" } },
        { status: 404 },
      ),
    ),
  );
  const { hook, invalidatedKeys } = setup();
  act(() => FakeEventSource.latest().fail({ closed: true }));
  await waitFor(() => expect(hook.result.current).toBe("gone"));
  expect(invalidatedKeys()).toContainEqual(keys.me);
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  act(() => {
    vi.advanceTimersByTime(RECONNECT_DELAY_MS * 3);
  });
  expect(FakeEventSource.instances).toHaveLength(1);
});

test("a failing reachability check still retries", async () => {
  server.use(http.get(`/api/workspaces/${WS}`, () => HttpResponse.error()));
  const { hook } = setup();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  act(() => FakeEventSource.latest().fail({ closed: true }));
  await act(async () => {
    await vi.waitFor(() => expect(vi.getTimerCount()).toBeGreaterThan(0));
    vi.advanceTimersByTime(RECONNECT_DELAY_MS);
  });
  expect(FakeEventSource.instances).toHaveLength(2);
  expect(hook.result.current).toBe("connecting");
});

test("switching workspaces closes the old stream; null turns it off", () => {
  const { hook } = setup();
  const first = FakeEventSource.latest();
  hook.rerender({ ws: WS2 });
  expect(first.closed).toBe(true);
  expect(FakeEventSource.latest().url).toBe(`/api/workspaces/${WS2}/events`);
  const second = FakeEventSource.latest();
  hook.rerender({ ws: null });
  expect(second.closed).toBe(true);
  expect(hook.result.current).toBe("off");
});

test("unmounting closes the stream and cancels a pending retry", () => {
  vi.useFakeTimers();
  const { hook } = setup();
  const source = FakeEventSource.latest();
  act(() => source.fail({ closed: true }));
  hook.unmount();
  act(() => {
    vi.advanceTimersByTime(RECONNECT_DELAY_MS * 2);
  });
  expect(FakeEventSource.instances).toHaveLength(1);
});

test("incident and budget changes refresh their queries", () => {
  const { invalidatedKeys } = setup();
  const source = FakeEventSource.latest();
  act(() => source.open());
  act(() => source.emit("changes", { agents: [], runs: [], incidents: ["i1"], budgets: true }));
  const seen = invalidatedKeys();
  expect(seen).toContainEqual(keys.incidentsAll(WS));
  expect(seen).toContainEqual(keys.incident(WS, "i1"));
  expect(seen).toContainEqual(keys.incidentSummary(WS));
  expect(seen).toContainEqual(keys.budgets(WS));
});

test("approval changes refresh their queries", () => {
  const { invalidatedKeys } = setup();
  const source = FakeEventSource.latest();
  act(() => source.open());
  act(() => source.emit("changes", { agents: ["a1"], runs: [], approvals: ["p1"] }));
  const seen = invalidatedKeys();
  expect(seen).toContainEqual(keys.approvalsAll(WS));
  expect(seen).toContainEqual(keys.approval(WS, "p1"));
  expect(seen).toContainEqual(keys.approvalSummary(WS));
  expect(seen).toContainEqual(keys.toolRules(WS, "a1"));
});

test("costs and budgets refetch at most every 10 seconds", () => {
  vi.useFakeTimers();
  const { invalidatedKeys } = setup();
  const source = FakeEventSource.latest();
  act(() => source.open());
  act(() => source.emit("changes", { agents: [], runs: [], budgets: true }));
  act(() => source.emit("changes", { agents: [], runs: [], budgets: true }));
  const same = (key: readonly unknown[]) =>
    invalidatedKeys().filter((k) => JSON.stringify(k) === JSON.stringify(key));
  expect(same(keys.costsAll(WS))).toHaveLength(1);
  expect(same(keys.budgets(WS))).toHaveLength(1);
  act(() => {
    vi.advanceTimersByTime(10_000);
  });
  expect(same(keys.costsAll(WS))).toHaveLength(2);
  expect(same(keys.budgets(WS))).toHaveLength(2);
});

test("a budgets signal is not held back by a recent costs refresh", () => {
  vi.useFakeTimers();
  const { invalidatedKeys } = setup();
  const source = FakeEventSource.latest();
  act(() => source.open());
  act(() => source.emit("changes", { agents: [], runs: [] }));
  act(() => source.emit("changes", { agents: [], runs: [], budgets: true }));
  expect(invalidatedKeys()).toContainEqual(keys.budgets(WS));
});
