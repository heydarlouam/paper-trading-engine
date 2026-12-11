/**
 * Display formatting.
 *
 * Everything here takes the API's exact decimal strings and produces something to
 * look at. Nothing here feeds a value back into a request: the strings the server
 * sent are the strings that go back, so a rounding decision made for a human's eyes
 * can never reach the ledger.
 */

const MONEY = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const PRICE = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 4,
});

const QUANTITY = new Intl.NumberFormat("en-US", {
  maximumFractionDigits: 8,
});

export function money(value: string | null | undefined): string {
  if (value == null) return "—";
  const parsed = Number(value);
  return Number.isFinite(parsed) ? MONEY.format(parsed) : value;
}

/** Money with an explicit sign, which is the second encoding channel for direction. */
export function signedMoney(value: string | null | undefined): string {
  if (value == null) return "—";
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return value;
  const sign = parsed > 0 ? "+" : parsed < 0 ? "−" : "";
  return `${sign}${MONEY.format(Math.abs(parsed))}`;
}

export function price(value: string | null | undefined): string {
  if (value == null) return "—";
  const parsed = Number(value);
  return Number.isFinite(parsed) ? PRICE.format(parsed) : value;
}

export function quantity(value: string | null | undefined): string {
  if (value == null) return "—";
  const parsed = Number(value);
  return Number.isFinite(parsed) ? QUANTITY.format(parsed) : value;
}

/** Margin ratio in percent. Null means undefined (no exposure) and shows as an em dash. */
export function marginRatio(bps: number | null | undefined): string {
  if (bps === null || bps === undefined || !Number.isFinite(bps)) return "—";
  return `${(bps / 100).toFixed(2)}%`;
}

/**
 * Show a figure only when the sample is large enough to mean something.
 * Applied to Sharpe, Sortino and annualised return, which are extrapolations, so every
 * page gates them the same way. Observed figures (total return, drawdown) are not gated.
 */
export function gatedByThisSample(value: number, significant: boolean, format: (v: number) => string): string {
  return significant && Number.isFinite(value) ? format(value) : "—";
}

export function percent(value: number, digits = 2): string {
  const sign = value > 0 ? "+" : value < 0 ? "−" : "";
  return `${sign}${Math.abs(value * 100).toFixed(digits)}%`;
}

export function ratio(value: number, digits = 2): string {
  return Number.isFinite(value) ? value.toFixed(digits) : "—";
}

/** -1, 0 or 1. Drives which colour token applies, and never the meaning on its own. */
export function direction(value: string | number | null | undefined): -1 | 0 | 1 {
  if (value == null) return 0;
  const parsed = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(parsed) || parsed === 0) return 0;
  return parsed > 0 ? 1 : -1;
}

export function directionClass(value: string | number | null | undefined): string {
  const sign = direction(value);
  return sign > 0 ? "up" : sign < 0 ? "down" : "text-ink-3";
}

export function clockTime(tsNs: number | null | undefined): string {
  if (tsNs == null) return "—";
  const date = new Date(tsNs / 1_000_000);
  return date.toLocaleTimeString("en-GB", { hour12: false });
}

export function relativeAge(tsNs: number | null | undefined): string {
  if (tsNs == null) return "never";
  const seconds = Math.max(0, Math.round((Date.now() - tsNs / 1_000_000) / 1000));
  if (seconds < 2) return "just now";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}

/** Seconds since the epoch, which is the unit the chart's time axis wants. */
export function toChartTime(tsNs: number): number {
  return Math.floor(tsNs / 1_000_000_000);
}
