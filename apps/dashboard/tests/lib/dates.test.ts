import { addDays, dayRange, formatDay, todayIn } from "@/lib/dates";

test("todayIn uses the time zone's calendar day", () => {
  const instant = new Date("2026-10-09T20:00:00Z");
  expect(todayIn("UTC", instant)).toBe("2026-10-09");
  expect(todayIn("Asia/Kolkata", instant)).toBe("2026-10-10"); // 01:30 the next day
  expect(todayIn("America/Los_Angeles", instant)).toBe("2026-10-09");
});

test("addDays crosses months, years and DST without drifting", () => {
  expect(addDays("2026-10-09", -13)).toBe("2026-09-26");
  expect(addDays("2026-12-31", 1)).toBe("2027-01-01");
  expect(addDays("2026-03-08", 1)).toBe("2026-03-09");
});

test("dayRange is inclusive", () => {
  expect(dayRange("2026-10-07", "2026-10-09")).toEqual(["2026-10-07", "2026-10-08", "2026-10-09"]);
  expect(dayRange("2026-10-09", "2026-10-08")).toEqual([]);
});

test("formatDay", () => {
  expect(formatDay("2026-10-09")).toBe("Oct 9");
});
