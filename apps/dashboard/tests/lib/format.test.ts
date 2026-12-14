import {
  formatDuration,
  formatMoney,
  formatRelative,
  formatTokens,
  formatTokensCompact,
  formatUnitPrice,
} from "@/lib/format";

test.each([
  ["0E-8", "$0.00"],
  ["0", "$0.00"],
  ["0.00000000", "$0.00"],
  ["0.00027000", "$0.00027"],
  ["0.000072", "$0.000072"],
  ["0.005", "$0.0050"],
  ["0.0099999", "$0.01"],
  ["0.01", "$0.01"],
  ["0.014", "$0.01"],
  ["0.015", "$0.02"],
  ["1234.5", "$1,234.50"],
  ["1E+3", "$1,000.00"],
  ["9999999999.99999999", "$10,000,000,000.00"],
  ["0.00000010", "$0.00000010"],
])("formatMoney(%s) = %s", (value, expected) => {
  expect(formatMoney(value)).toBe(expected);
});

test("formatMoney handles missing and bad values", () => {
  expect(formatMoney(null)).toBe("—");
  expect(formatMoney(undefined)).toBe("—");
  expect(formatMoney("nope")).toBe("—");
});

test.each([
  ["2.50000000", "$2.50"],
  ["0.07500000", "$0.075"],
  ["0.12345", "$0.1235"],
  ["15", "$15.00"],
])("formatUnitPrice(%s) = %s", (value, expected) => {
  expect(formatUnitPrice(value)).toBe(expected);
});

test("tokens", () => {
  expect(formatTokens(1234567)).toBe("1,234,567");
  expect(formatTokens(null)).toBe("—");
  expect(formatTokensCompact(999)).toBe("999");
  expect(formatTokensCompact(1000)).toBe("1k");
  expect(formatTokensCompact(12345)).toBe("12.3k");
  expect(formatTokensCompact(999_999)).toBe("1M");
  expect(formatTokensCompact(2_500_000)).toBe("2.5M");
  expect(formatTokensCompact(3_000_000_000)).toBe("3B");
});

test.each([
  [null, "—"],
  [0, "0 ms"],
  [850, "850 ms"],
  [12_400, "12.4 s"],
  [59_940, "59.9 s"],
  [59_960, "1 m 00 s"],
  [185_000, "3 m 05 s"],
  [8_040_000, "2 h 14 m"],
])("formatDuration(%s) = %s", (ms, expected) => {
  expect(formatDuration(ms)).toBe(expected);
});

test("formatRelative", () => {
  const now = Date.parse("2026-10-09T12:00:00Z");
  expect(formatRelative(null, now)).toBe("never");
  expect(formatRelative("2026-10-09T11:59:58Z", now)).toBe("just now");
  expect(formatRelative("2026-10-09T12:00:30Z", now)).toBe("just now");
  expect(formatRelative("2026-10-09T11:59:48Z", now)).toBe("12 s ago");
  expect(formatRelative("2026-10-09T11:45:00Z", now)).toBe("15 min ago");
  expect(formatRelative("2026-10-09T09:00:00Z", now)).toBe("3 h ago");
  expect(formatRelative("2026-10-06T12:00:00Z", now)).toBe("3 d ago");
});
