import { parseDecimal, pow10, rescale } from "@/lib/decimal";

const DASH = "—";
const symbols = new Map<string, string>();

export function currencySymbol(currency: string): string {
  let symbol = symbols.get(currency);
  if (symbol === undefined) {
    try {
      symbol =
        new Intl.NumberFormat("en", {
          style: "currency",
          currency,
          currencyDisplay: "narrowSymbol",
        })
          .formatToParts(0)
          .find((part) => part.type === "currency")?.value ?? `${currency} `;
    } catch {
      symbol = `${currency} `;
    }
    if (symbol === currency) symbol = `${currency} `; // no symbol known: "XTS 1.00"
    symbols.set(currency, symbol);
  }
  return symbol;
}

function group(digits: string): string {
  return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** A workspace-currency amount from a decimal string, to two decimals: "₹1,234.50". */
export function formatAmount(value: string | null | undefined, currency: string): string {
  if (value == null) return DASH;
  const parsed = parseDecimal(value);
  if (!parsed) return DASH;
  const cents = rescale(parsed, 2);
  const negative = cents < 0n;
  const digits = (negative ? -cents : cents).toString().padStart(3, "0");
  const whole = group(digits.slice(0, -2));
  return `${negative ? "-" : ""}${currencySymbol(currency)}${whole}.${digits.slice(-2)}`;
}

/** part / whole as a percentage, for bar widths only (never for showing money). */
export function percentOf(part: string, whole: string): number {
  const a = parseDecimal(part);
  const b = parseDecimal(whole);
  if (!a || !b || b.int === 0n) return 0;
  const scale = Math.max(a.scale, b.scale);
  const left = a.int * pow10(scale - a.scale);
  const right = b.int * pow10(scale - b.scale);
  return Number((left * 10_000n) / right) / 100;
}
