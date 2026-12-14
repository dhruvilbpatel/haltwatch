import { type Decimal, parseDecimal, pow10, rescale } from "@/lib/decimal";

const DASH = "—";

function group(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

function formatScaled(value: bigint, places: number): string {
  const negative = value < 0n;
  const digits = (negative ? -value : value).toString().padStart(places + 1, "0");
  const whole = group(digits.slice(0, digits.length - places));
  const fraction = places ? `.${digits.slice(digits.length - places)}` : "";
  return `${negative ? "-" : ""}${whole}${fraction}`;
}

/** USD from a decimal string: cents at or above one cent, two significant digits below. */
export function formatMoney(value: string | null | undefined): string {
  if (value == null) return DASH;
  const parsed = parseDecimal(value);
  if (!parsed) return DASH;
  if (parsed.int === 0n) return "$0.00";
  const sign = parsed.int < 0n ? "-" : "";
  const magnitude: Decimal = { int: parsed.int < 0n ? -parsed.int : parsed.int, scale: parsed.scale };
  if (magnitude.int * 100n >= pow10(magnitude.scale)) {
    return `${sign}$${formatScaled(rescale(magnitude, 2), 2)}`;
  }
  const leadingZeros = magnitude.scale - magnitude.int.toString().length;
  const places = leadingZeros + 2;
  const rounded = rescale(magnitude, places);
  if (rounded * 100n >= pow10(places)) return `${sign}$0.01`; // rounding reached a cent
  return `${sign}$${formatScaled(rounded, places)}`;
}

/** A per-million-token price: up to four decimals, at least two. */
export function formatUnitPrice(value: string | null | undefined): string {
  if (value == null) return DASH;
  const parsed = parseDecimal(value);
  if (!parsed) return DASH;
  const text = formatScaled(rescale(parsed, 4), 4).replace(/(\.\d{2}\d*?)0+$/, "$1");
  return `$${text}`;
}

export function formatTokens(value: number | null | undefined): string {
  return value == null ? DASH : value.toLocaleString("en-US");
}

function trimmed(value: number): string {
  return value.toFixed(1).replace(/\.0$/, "");
}

export function formatTokensCompact(value: number | null | undefined): string {
  if (value == null) return DASH;
  if (value < 1000) return String(value);
  if (value < 999_950) return `${trimmed(value / 1000)}k`;
  if (value < 999_950_000) return `${trimmed(value / 1_000_000)}M`;
  return `${trimmed(value / 1_000_000_000)}B`;
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null) return DASH;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 59_950) return `${(ms / 1000).toFixed(1)} s`;
  const totalSeconds = Math.round(ms / 1000);
  if (totalSeconds < 3600) {
    const minutes = Math.floor(totalSeconds / 60);
    const seconds = totalSeconds % 60;
    return `${minutes} m ${String(seconds).padStart(2, "0")} s`;
  }
  const totalMinutes = Math.floor(totalSeconds / 60);
  return `${Math.floor(totalMinutes / 60)} h ${totalMinutes % 60} m`;
}

export function formatRelative(iso: string | null | undefined, nowMs: number): string {
  if (!iso) return "never";
  const seconds = Math.floor((nowMs - Date.parse(iso)) / 1000);
  if (seconds < 5) return "just now";
  if (seconds < 60) return `${seconds} s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86_400) return `${Math.floor(seconds / 3600)} h ago`;
  return `${Math.floor(seconds / 86_400)} d ago`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return DASH;
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "medium" });
}

/** "in 5 h", "in 12 min", "in 3 d"; "now" once the time has passed. */
export function formatUntil(iso: string | null | undefined, nowMs: number): string {
  if (!iso) return DASH;
  const seconds = Math.floor((Date.parse(iso) - nowMs) / 1000);
  if (seconds <= 0) return "now";
  if (seconds < 3600) return `in ${Math.max(1, Math.floor(seconds / 60))} min`;
  if (seconds < 86_400) return `in ${Math.floor(seconds / 3600)} h`;
  return `in ${Math.floor(seconds / 86_400)} d`;
}
