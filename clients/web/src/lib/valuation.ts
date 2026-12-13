/**
 * Turn an `account.valuation_updated` payload into the fields it actually carries.
 *
 * Pure on purpose: the store folds the result into state, and the tests check the fold
 * without a WebSocket. The server sends exact decimal strings; this module copies them and
 * never recomputes ledger or margin arithmetic.
 *
 * `margin_level_bps` is nullable. `null` means there is no used margin and the ratio
 * is undefined; it must reach the UI as null, not as zero.
 */
import type { Balances, Risk, StreamEvent } from "./types";

type Payload = StreamEvent["payload"];

export interface ValuationPatch {
  accountId: string;
  balances: Partial<Balances>;
  risk: Partial<Risk>;
}

function text(payload: Payload, key: string): string | undefined {
  const value = payload[key];
  return typeof value === "string" ? value : undefined;
}

export function valuationPatch(payload: Payload): ValuationPatch | null {
  const accountId = text(payload, "account_id");
  if (!accountId) return null;

  const balances: Partial<Balances> = {};
  const risk: Partial<Risk> = {};

  const cash = text(payload, "cash");
  const balance = text(payload, "balance");
  const equity = text(payload, "equity");
  const usedMargin = text(payload, "used_margin");
  const freeMargin = text(payload, "free_margin");
  const unrealized = text(payload, "unrealized_pnl");
  const realized = text(payload, "realized_pnl");
  const fees = text(payload, "fees");
  const maintenance = text(payload, "maintenance_requirement");
  const excess = text(payload, "excess");
  const deficiency = text(payload, "deficiency");
  const pendingMargin = text(payload, "pending_margin");
  if (cash !== undefined) balances.cash = cash;
  if (balance !== undefined) {
    balances.balance = balance;
    risk.balance = balance;
  }
  if (equity !== undefined) {
    balances.equity = equity;
    risk.equity = equity;
  }
  if (usedMargin !== undefined) risk.used_margin = usedMargin;
  if (freeMargin !== undefined) risk.free_margin = freeMargin;
  if (unrealized !== undefined) balances.unrealized_pnl = unrealized;
  if (realized !== undefined) balances.realized_pnl = realized;
  if (fees !== undefined) balances.fees = fees;
  if (maintenance !== undefined) risk.maintenance_requirement = maintenance;
  if (excess !== undefined) risk.excess = excess;
  if (deficiency !== undefined) risk.deficiency = deficiency;
  if (pendingMargin !== undefined) risk.pending_margin = pendingMargin;

  if (typeof payload.stale_marks === "boolean") risk.stale_marks = payload.stale_marks;

  if ("margin_level_bps" in payload) {
    const level = payload.margin_level_bps;
    if (level === null) risk.margin_level_bps = null;
    else if (typeof level === "number") risk.margin_level_bps = level;
  }

  return { accountId, balances, risk };
}

/**
 * Fold a patch into the current balances and risk. A field absent from the patch keeps its
 * previous value; a `null` ratio is carried as `null`, because the spread copies it.
 */
export function mergeValuation(
  balances: Balances | null,
  risk: Risk | null,
  patch: ValuationPatch,
): { balances: Balances | null; risk: Risk | null } {
  return {
    balances: balances ? { ...balances, ...patch.balances } : balances,
    risk: risk ? { ...risk, ...patch.risk } : risk,
  };
}
