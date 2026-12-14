import { formatUntil } from "@/lib/format";
import { currencySymbol, formatAmount, percentOf } from "@/lib/money";

test("amounts use the currency's symbol and two decimals, exactly", () => {
  expect(formatAmount("1234.5", "INR")).toBe("₹1,234.50");
  expect(formatAmount("0.3105", "INR")).toBe("₹0.31");
  expect(formatAmount("0E-8", "USD")).toBe("$0.00");
  expect(formatAmount("-2.005", "EUR")).toBe("-€2.01");
  expect(formatAmount(null, "INR")).toBe("—");
  expect(currencySymbol("XTS")).toBe("XTS ");
});

test("percentOf is for drawing only and never divides by zero", () => {
  expect(percentOf("50", "200")).toBe(25);
  expect(percentOf("0.3105", "0.38")).toBeCloseTo(81.71, 2);
  expect(percentOf("1", "0")).toBe(0);
});

test("formatUntil counts down", () => {
  const now = Date.parse("2026-10-10T12:00:00Z");
  expect(formatUntil("2026-10-10T17:00:00Z", now)).toBe("in 5 h");
  expect(formatUntil("2026-10-10T12:12:00Z", now)).toBe("in 12 min");
  expect(formatUntil("2026-10-13T12:00:00Z", now)).toBe("in 3 d");
  expect(formatUntil("2026-10-10T11:00:00Z", now)).toBe("now");
});
