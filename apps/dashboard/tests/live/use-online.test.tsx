import { act, renderHook } from "@testing-library/react";
import { useOnline } from "@/live/use-online";

test("follows the browser's online and offline events", () => {
  let online = true;
  Object.defineProperty(navigator, "onLine", { configurable: true, get: () => online });
  const { result } = renderHook(() => useOnline());
  expect(result.current).toBe(true);
  online = false;
  act(() => {
    window.dispatchEvent(new Event("offline"));
  });
  expect(result.current).toBe(false);
  online = true;
  act(() => {
    window.dispatchEvent(new Event("online"));
  });
  expect(result.current).toBe(true);
});
