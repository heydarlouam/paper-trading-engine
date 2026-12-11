/**
 * Turn an `account.valuation_updated` payload into the fields it actually carries.
 *
 * Pure on purpose: the store folds the result into state, and the tests check the fold
 * without a WebSocket. The server sends exact decimal strings; this module copies them and
 * never recomputes ledger or margin arithmetic.
 *
 * `margin_ratio_bps` is the one nullable field. `null` means the ratio is undefined (no
 * exposure) and must reach the UI as null, not as zero. A missing key means "this event
 * does not say", and leaves the previous value alone.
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
  const equity = text(payload, "equity");
  const unrealized = text(payload, "unrealized_pnl");
  const realized = text(payload, "realized_pnl");
  const fees = text(payload, "fees");
  if (cash !== undefined) balances.cash = cash;
  if (equity !== undefined) {
    balances.equity = equity;
    risk.equity = equity;
  }
  if (unrealized !== undefined) balances.unrealized_pnl = unrealized;
  if (realized !== undefined) balances.realized_pnl = realized;
  if (fees !== undefined) balances.fees = fees;

  const requirement = text(payload, "maintenance_requirement");
  const excess = text(payload, "excess");
  const deficiency = text(payload, "deficiency");
  const pendingMargin = text(payload, "pending_margin");
  const pendingCash = text(payload, "pending_cash");
  if (requirement !== undefined) risk.maintenance_requirement = requirement;
  if (excess !== undefined) risk.excess = excess;
  if (deficiency !== undefined) risk.deficiency = deficiency;
  if (pendingMargin !== undefined) risk.pending_margin = pendingMargin;
  if (pendingCash !== undefined) risk.pending_cash = pendingCash;

  if (typeof payload.stale_marks === "boolean") risk.stale_marks = payload.stale_marks;

  if ("margin_ratio_bps" in payload) {
    const ratio = payload.margin_ratio_bps;
    if (ratio === null) risk.margin_ratio_bps = null;
    else if (typeof ratio === "number") risk.margin_ratio_bps = ratio;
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
