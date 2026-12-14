/**
 * Exact arithmetic on the API's decimal strings ("0.00027000", "0E-8", "1.5E+2").
 * Money never becomes a JS number except to draw a chart.
 */
export interface Decimal {
  int: bigint;
  scale: number; // value = int / 10^scale, scale >= 0
}

const PATTERN = /^\s*([+-])?(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d{1,4}))?\s*$/;
const MAX_EXPONENT = 400;
const ZERO: Decimal = { int: 0n, scale: 0 };

export function pow10(n: number): bigint {
  return 10n ** BigInt(n);
}

function abs(value: bigint): bigint {
  return value < 0n ? -value : value;
}

export function parseDecimal(text: string): Decimal | null {
  const match = PATTERN.exec(text);
  if (!match) return null;
  const [, sign, whole = "", fraction = "", exponentText] = match;
  if (!whole && !fraction) return null;
  const exponent = exponentText ? Number.parseInt(exponentText, 10) : 0;
  if (Math.abs(exponent) > MAX_EXPONENT) return null;
  let int = BigInt(`${whole}${fraction}` || "0");
  if (sign === "-") int = -int;
  let scale = fraction.length - exponent;
  if (scale < 0) {
    int *= pow10(-scale);
    scale = 0;
  }
  return { int, scale };
}

/** The value as an integer count of 10^-places, rounding half away from zero. */
export function rescale(value: Decimal, places: number): bigint {
  if (value.scale <= places) return value.int * pow10(places - value.scale);
  const divisor = pow10(value.scale - places);
  const magnitude = abs(value.int);
  let quotient = magnitude / divisor;
  if ((magnitude % divisor) * 2n >= divisor) quotient += 1n;
  return value.int < 0n ? -quotient : quotient;
}

export function decimalToString(value: Decimal): string {
  const digits = abs(value.int).toString().padStart(value.scale + 1, "0");
  const whole = digits.slice(0, digits.length - value.scale);
  const fraction = digits.slice(digits.length - value.scale).replace(/0+$/, "");
  const sign = value.int < 0n ? "-" : "";
  return `${sign}${whole}${fraction ? `.${fraction}` : ""}`;
}

function align(a: Decimal, b: Decimal): [bigint, bigint, number] {
  const scale = Math.max(a.scale, b.scale);
  return [a.int * pow10(scale - a.scale), b.int * pow10(scale - b.scale), scale];
}

export function addDecimals(values: Iterable<string | null | undefined>): string {
  let total = ZERO;
  for (const value of values) {
    if (value == null) continue;
    const parsed = parseDecimal(value);
    if (!parsed) continue;
    const [left, right, scale] = align(total, parsed);
    total = { int: left + right, scale };
  }
  return decimalToString(total);
}

export function compareDecimals(a: string, b: string): -1 | 0 | 1 {
  const [left, right] = align(parseDecimal(a) ?? ZERO, parseDecimal(b) ?? ZERO);
  return left < right ? -1 : left > right ? 1 : 0;
}
