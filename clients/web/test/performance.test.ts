import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { performanceFigures } from "../src/lib/performance.ts";
import type { Metrics } from "../src/lib/types.ts";

const metrics = (periods: number): Metrics => ({
  account_id: "acct-1", periods, is_significant: periods >= 30,
  total_return: 0.05, annualized_return: 0.9, volatility: 0.2, sharpe: 1.5, sortino: 2.1,
  calmar: 1, max_drawdown: -0.03, max_drawdown_amount: "300", win_rate: 0.6,
  best_period: 0.02, worst_period: -0.01, starting_equity: "10000", ending_equity: "10500",
});

describe("performance: one figure set for every page", () => {
  it("hides the extrapolated figures below 30 periods", () => {
    const f = performanceFigures(metrics(12));
    assert.equal(f.annualisedReturn, "—");
    assert.equal(f.sharpe, "—");
    assert.equal(f.sortino, "—");
    assert.equal(f.sample, "12 periods · limited sample");
  });

  it("shows the extrapolated figures at exactly 30 periods", () => {
    const f = performanceFigures(metrics(30));
    assert.notEqual(f.annualisedReturn, "—");
    assert.equal(f.sharpe, "1.50");
    assert.equal(f.sample, "30 periods · significant sample");
  });

  it("never gates observed figures", () => {
    const f = performanceFigures(metrics(3));
    assert.equal(f.totalReturn, "+5.00%");
    assert.equal(f.maxDrawdown, "−3.00%");
    assert.equal(f.maxDrawdownAmount, "300");
  });

  it("is deterministic: the same metrics give the same figures on any call", () => {
    assert.deepEqual(performanceFigures(metrics(30)), performanceFigures(metrics(30)));
  });
});
