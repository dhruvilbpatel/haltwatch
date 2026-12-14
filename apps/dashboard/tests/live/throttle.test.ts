import { createTrailingThrottle } from "@/live/throttle";

test("runs at once, then at most once per window with the latest task", () => {
  vi.useFakeTimers();
  const calls: string[] = [];
  const throttle = createTrailingThrottle(10_000);
  throttle.run("costs", () => calls.push("first"));
  throttle.run("costs", () => calls.push("second"));
  throttle.run("costs", () => calls.push("third"));
  expect(calls).toEqual(["first"]);
  vi.advanceTimersByTime(9_999);
  expect(calls).toEqual(["first"]);
  vi.advanceTimersByTime(1);
  expect(calls).toEqual(["first", "third"]);
  throttle.cancel();
});

test("each key keeps its own window", () => {
  vi.useFakeTimers();
  const calls: string[] = [];
  const throttle = createTrailingThrottle(10_000);
  throttle.run("costs", () => calls.push("costs 1"));
  vi.advanceTimersByTime(4_000);
  throttle.run("budgets", () => calls.push("budgets 1"));
  throttle.run("costs", () => calls.push("costs 2"));
  expect(calls).toEqual(["costs 1", "budgets 1"]);
  vi.advanceTimersByTime(6_000);
  expect(calls).toEqual(["costs 1", "budgets 1", "costs 2"]);
  throttle.cancel();
});

test("cancel drops waiting tasks", () => {
  vi.useFakeTimers();
  const calls: string[] = [];
  const throttle = createTrailingThrottle(10_000);
  throttle.run("costs", () => calls.push("first"));
  throttle.run("costs", () => calls.push("second"));
  throttle.cancel();
  vi.advanceTimersByTime(20_000);
  expect(calls).toEqual(["first"]);
});
