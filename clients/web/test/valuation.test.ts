import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { mergeValuation, valuationPatch } from "../src/lib/valuation.ts";

const base = { account_id: "acct-1", cash: "100", equity: "120", unrealized_pnl: "5",
  realized_pnl: "2", fees: "0.4", maintenance_requirement: "34", excess: "86",
  deficiency: "0", pending_margin: "0", pending_cash: "0", stale_marks: false };

describe("valuationPatch: margin_ratio_bps as a nullable field", () => {
  it("passes a number through as a number", () => {
    const patch = valuationPatch({ ...base, margin_ratio_bps: 12500 });
    assert.equal(patch?.risk.margin_ratio_bps, 12500);
  });

  it("passes null through as null: undefined is not zero", () => {
    const patch = valuationPatch({ ...base, margin_ratio_bps: null });
    assert.ok(patch);
    assert.ok("margin_ratio_bps" in patch.risk, "null must be carried, not dropped");
    assert.equal(patch.risk.margin_ratio_bps, null);
  });

  it("leaves the previous value alone when the event does not carry the field", () => {
    const patch = valuationPatch({ ...base });
    assert.ok(patch);
    assert.equal("margin_ratio_bps" in patch.risk, false);
  });

  it("ignores a malformed ratio rather than inventing one", () => {
    const patch = valuationPatch({ ...base, margin_ratio_bps: "12500" as unknown as number });
    assert.ok(patch);
    assert.equal("margin_ratio_bps" in patch.risk, false);
  });

  it("copies exact decimal strings and never recomputes them", () => {
    const patch = valuationPatch({ ...base, equity: "119.999999999" });
    assert.equal(patch?.balances.equity, "119.999999999");
    assert.equal(patch?.risk.equity, "119.999999999");
  });

  it("returns null without an account id, so an unowned event is ignored", () => {
    assert.equal(valuationPatch({ cash: "1" }), null);
  });
});

describe("mergeValuation: the fold the store performs", () => {
  const balances = { cash: "1", equity: "1", unrealized_pnl: "0", realized_pnl: "0", fees: "0" } as never;
  const risk = { equity: "1", margin_ratio_bps: 5000, stale_marks: false } as never;

  it("carries a null ratio into state, so the UI can show a dash", () => {
    const patch = valuationPatch({ ...base, margin_ratio_bps: null });
    assert.ok(patch);
    const merged = mergeValuation(balances, risk, patch);
    assert.ok(merged.risk);
    assert.equal(merged.risk.margin_ratio_bps, null);
  });

  it("keeps the previous ratio when the event does not carry one", () => {
    const patch = valuationPatch({ ...base });
    assert.ok(patch);
    const merged = mergeValuation(balances, risk, patch);
    assert.equal(merged.risk?.margin_ratio_bps, 5000);
  });

  it("does not invent state before the first snapshot arrives", () => {
    const patch = valuationPatch({ ...base, margin_ratio_bps: 1 });
    assert.ok(patch);
    const merged = mergeValuation(null, null, patch);
    assert.equal(merged.balances, null);
    assert.equal(merged.risk, null);
  });
});
