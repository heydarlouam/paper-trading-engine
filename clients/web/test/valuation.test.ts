import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { mergeValuation, valuationPatch } from "../src/lib/valuation.ts";

const base = {
  account_id: "acct-1",
  balance: "100",
  cash: "80",
  equity: "120",
  used_margin: "10",
  free_margin: "105",
  margin_level_bps: 120000,
  unrealized_pnl: "20",
  realized_pnl: "2",
  fees: "0.4",
  maintenance_requirement: "3.4",
  excess: "116.6",
  deficiency: "0",
  pending_margin: "5",
  pending_cash: "0",
  stale_marks: false,
};

describe("valuationPatch: live CFD account values", () => {
  it("copies exact monetary strings into balance and risk", () => {
    const patch = valuationPatch({ ...base, balance: "119.999999999", equity: "121.25" });
    assert.equal(patch?.balances.balance, "119.999999999");
    assert.equal(patch?.risk.balance, "119.999999999");
    assert.equal(patch?.balances.equity, "121.25");
    assert.equal(patch?.risk.equity, "121.25");
  });

  it("copies margin reservations and derived margin fields without recalculation", () => {
    const patch = valuationPatch({ ...base, pending_margin: "7.125", free_margin: "90.5" });
    assert.equal(patch?.risk.pending_margin, "7.125");
    assert.equal(patch?.risk.free_margin, "90.5");
    assert.equal(patch?.risk.used_margin, "10");
    assert.equal(patch?.risk.maintenance_requirement, "3.4");
  });

  it("passes null margin level through: undefined is not zero", () => {
    const patch = valuationPatch({ ...base, margin_level_bps: null });
    assert.ok(patch);
    assert.ok("margin_level_bps" in patch.risk);
    assert.equal(patch.risk.margin_level_bps, null);
  });

  it("leaves margin level unchanged when the event omits it", () => {
    const { margin_level_bps: _level, ...withoutLevel } = base;
    const patch = valuationPatch(withoutLevel);
    assert.ok(patch);
    assert.equal("margin_level_bps" in patch.risk, false);
  });

  it("ignores a malformed margin level", () => {
    const patch = valuationPatch({ ...base, margin_level_bps: "120000" as unknown as number });
    assert.ok(patch);
    assert.equal("margin_level_bps" in patch.risk, false);
  });

  it("returns null without an account id", () => {
    assert.equal(valuationPatch({ cash: "1" }), null);
  });
});

describe("mergeValuation: the fold the store performs", () => {
  const balances = {
    account_id: "acct-1",
    balance: "100",
    cash: "80",
    equity: "100",
    securities: "0",
    securities_sold_short: "0",
    realized_pnl: "0",
    fees: "0",
    opening_balance: "100",
    admin_adjustments: "0",
    withdrawals: "0",
    unrealized_pnl: "0",
  };
  const risk = {
    account_id: "acct-1",
    state: "HEALTHY" as const,
    balance: "100",
    equity: "100",
    used_margin: "10",
    free_margin: "90",
    maintenance_requirement: "3",
    excess: "97",
    deficiency: "0",
    margin_level_bps: 100000,
    pending_margin: "0",
    stale_marks: false,
  };

  it("carries a null margin level into state", () => {
    const patch = valuationPatch({ ...base, margin_level_bps: null });
    assert.ok(patch);
    const merged = mergeValuation(balances, risk, patch);
    assert.equal(merged.risk?.margin_level_bps, null);
  });

  it("keeps the previous margin level when the event omits it", () => {
    const { margin_level_bps: _level, ...withoutLevel } = base;
    const patch = valuationPatch(withoutLevel);
    assert.ok(patch);
    const merged = mergeValuation(balances, risk, patch);
    assert.equal(merged.risk?.margin_level_bps, 100000);
  });

  it("does not invent state before the first snapshot arrives", () => {
    const patch = valuationPatch({ ...base, margin_level_bps: 1 });
    assert.ok(patch);
    const merged = mergeValuation(null, null, patch);
    assert.equal(merged.balances, null);
    assert.equal(merged.risk, null);
  });
});
