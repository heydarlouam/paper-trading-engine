import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { buildCandles, TIMEFRAMES } from "../src/lib/candles.ts";

describe("timeframe candle aggregation", () => {
  it("exposes the requested minute, hour, day, week and month intervals", () => {
    assert.deepEqual(TIMEFRAMES.map((item) => item.id), [
      "1m", "2m", "3m", "4m", "5m", "6m", "10m", "12m", "15m", "20m", "30m",
      "1H", "2H", "3H", "4H", "6H", "8H", "1D", "1W", "1M",
    ]);
  });

  it("builds OHLC candles in chronological order", () => {
    const candles = buildCandles([
      { time: 125, value: 10 },
      { time: 165, value: 14 },
      { time: 185, value: 8 },
      { time: 205, value: 12 },
    ], 60);
    assert.deepEqual(candles, [
      { time: 120, open: 10, high: 14, low: 8, close: 8 },
      { time: 180, open: 12, high: 12, low: 12, close: 12 },
    ]);
  });

  it("ignores invalid points and rejects invalid intervals", () => {
    assert.deepEqual(buildCandles([{ time: 1, value: Number.NaN }], 60), []);
    assert.deepEqual(buildCandles([{ time: 1, value: 10 }], 0), []);
  });
});
