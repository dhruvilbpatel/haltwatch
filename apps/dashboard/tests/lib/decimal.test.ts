import {
  addDecimals,
  compareDecimals,
  decimalToString,
  parseDecimal,
  rescale,
} from "@/lib/decimal";

test.each([
  ["0.00027000", { int: 27000n, scale: 8 }],
  ["0E-8", { int: 0n, scale: 8 }],
  ["1.5E+2", { int: 150n, scale: 0 }],
  ["-2.5", { int: -25n, scale: 1 }],
  [".5", { int: 5n, scale: 1 }],
  ["7.", { int: 7n, scale: 0 }],
  [" 12 ", { int: 12n, scale: 0 }],
])("parses %s", (text, expected) => {
  expect(parseDecimal(text)).toEqual(expected);
});

test.each(["", ".", "abc", "1.2.3", "1e", "NaN", "1e999999"])("rejects %j", (text) => {
  expect(parseDecimal(text)).toBeNull();
});

test("rescale rounds half away from zero", () => {
  expect(rescale(parseDecimal("1.005")!, 2)).toBe(101n);
  expect(rescale(parseDecimal("1.004")!, 2)).toBe(100n);
  expect(rescale(parseDecimal("-1.005")!, 2)).toBe(-101n);
  expect(rescale(parseDecimal("3")!, 2)).toBe(300n);
});

test("decimalToString trims trailing zeros", () => {
  expect(decimalToString(parseDecimal("0.00027000")!)).toBe("0.00027");
  expect(decimalToString(parseDecimal("0E-8")!)).toBe("0");
  expect(decimalToString(parseDecimal("-12.50")!)).toBe("-12.5");
});

test("addDecimals is exact where floats are not", () => {
  const tiny = Array.from({ length: 1000 }, () => "0.00000010");
  expect(addDecimals(tiny)).toBe("0.0001");
  expect(addDecimals(["0.1", "0.2"])).toBe("0.3");
  expect(addDecimals(["1.5", null, undefined, "garbage", "2E+1"])).toBe("21.5");
  expect(addDecimals([])).toBe("0");
});

test("compareDecimals", () => {
  expect(compareDecimals("0.10", "0.1")).toBe(0);
  expect(compareDecimals("0.0009", "0.001")).toBe(-1);
  expect(compareDecimals("1E+1", "9.99")).toBe(1);
});
