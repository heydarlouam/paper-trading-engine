import type { Fill, Side } from "./types";

const SCALE = 1_000_000_000n;

function scaled(value: string): bigint {
  const match = /^(-?)(\d+)(?:\.(\d+))?$/.exec(value);
  if (!match) throw new Error("Invalid fixed-point quantity: " + value);
  const fraction = (match[3] ?? "").padEnd(9, "0").slice(0, 9);
  const result = BigInt(match[2] ?? "0") * SCALE + BigInt(fraction || "0");
  return match[1] === "-" ? -result : result;
}

function decimal(value: bigint): string {
  const negative = value < 0n;
  const absolute = negative ? -value : value;
  const whole = absolute / SCALE;
  const fraction = (absolute % SCALE).toString().padStart(9, "0").replace(/0+$/, "");
  return (negative ? "-" : "") + whole.toString() + (fraction ? "." + fraction : "");
}

export interface TradeCycle {
  id: string;
  positionId: string | null;
  symbol: string;
  side: Side;
  openedAtNs: number;
  closedAtNs: number;
  entryQuantity: string;
  exitQuantity: string;
  entryPrice: string;
  exitPrice: string;
  fills: Fill[];
}

function weightedAveragePrice(fills: Fill[]): string {
  let quantity = 0n;
  let notional = 0n;
  for (const fill of fills) {
    const size = scaled(fill.quantity);
    quantity += size;
    notional += scaled(fill.price) * size;
  }
  if (quantity === 0n) return "0";
  return decimal(notional / quantity);
}

/**
 * A trade cycle is the lifecycle of one hedge position, not an individual order.
 * Fills are authoritative; position_id is the stable link shared by entry and exit
 * executions. Unknown legacy fills are not guessed into a trade.
 */
export function buildTradeCycles(fills: Fill[]): TradeCycle[] {
  const groups = new Map<string, Fill[]>();
  for (const fill of fills) {
    const key = fill.position_id ? "position:" + fill.position_id : "unlinked:" + fill.id;
    const group = groups.get(key);
    if (group) group.push(fill);
    else groups.set(key, [fill]);
  }

  const cycles: TradeCycle[] = [];
  for (const [key, executions] of groups) {
    const sorted = [...executions].sort(
      (a, b) => a.executed_at_ns - b.executed_at_ns || a.id.localeCompare(b.id),
    );
    const first = sorted.at(0);
    const last = sorted.at(-1);
    if (!first || !last) continue;
    const side = first.side;
    const entrySide = side;
    const exitSide: Side = side === "BUY" ? "SELL" : "BUY";
    const net = sorted.reduce(
      (total, fill) => total + (fill.side === "BUY" ? scaled(fill.quantity) : -scaled(fill.quantity)),
      0n,
    );
    const hasEntry = sorted.some((fill) => fill.side === entrySide);
    const hasExit = sorted.some((fill) => fill.side === exitSide);
    if (!first.position_id || !hasEntry || !hasExit || net !== 0n) continue;

    const entryFills = sorted.filter((fill) => fill.side === entrySide);
    const exitFills = sorted.filter((fill) => fill.side === exitSide);
    const entryQuantity = entryFills.reduce(
      (total, fill) => total + scaled(fill.quantity),
      0n,
    );
    const exitQuantity = exitFills.reduce(
      (total, fill) => total + scaled(fill.quantity),
      0n,
    );

    cycles.push({
      id: key,
      positionId: first.position_id,
      symbol: first.symbol,
      side,
      openedAtNs: first.executed_at_ns,
      closedAtNs: last.executed_at_ns,
      entryQuantity: decimal(entryQuantity),
      exitQuantity: decimal(exitQuantity),
      entryPrice: weightedAveragePrice(entryFills),
      exitPrice: weightedAveragePrice(exitFills),
      fills: sorted,
    });
  }

  return cycles.sort((a, b) => b.closedAtNs - a.closedAtNs);
}
