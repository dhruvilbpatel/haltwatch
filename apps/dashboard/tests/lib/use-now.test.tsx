import { act, renderHook } from "@testing-library/react";
import { useNow } from "@/lib/use-now";

test("useNow ticks once a second for every subscriber", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-10-09T12:00:00Z"));
  const first = renderHook(() => useNow());
  const second = renderHook(() => useNow());
  const start = first.result.current;
  act(() => {
    vi.advanceTimersByTime(1000);
  });
  expect(first.result.current).toBe(start + 1000);
  expect(second.result.current).toBe(first.result.current);
  first.unmount();
  second.unmount();
});
