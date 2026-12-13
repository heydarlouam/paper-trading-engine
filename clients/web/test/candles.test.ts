import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { buildCandles, TIMEFRAMES } from "../src/lib/candles.ts";
const minute = TIMEFRAMES.find((item) => item.id === "1m")!;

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
    ], minute);
    assert.deepEqual(candles, [
      { time: 120, open: 10, high: 14, low: 8, close: 8 },
      { time: 180, open: 12, high: 12, low: 12, close: 12 },
    ]);
  });

  it("aligns weekly candles to Monday and monthly candles to calendar months", () => {\n    const weekly = buildCandles([{ time: Date.UTC(2026, 11, 14) / 1000, value: 10 }], TIMEFRAMES.find((item) => item.id === "1W")!);\n    assert.equal(new Date(weekly[0].time * 1000).getUTCDay(), 1);\n    const monthly = buildCandles([{ time: Date.UTC(2026, 11, 14) / 1000, value: 10 }], TIMEFRAMES.find((item) => item.id === "1M")!);\n    assert.equal(new Date(monthly[0].time * 1000).getUTCDate(), 1);\n  });\n\n  it("ignores invalid points and rejects invalid intervals", () => {
    assert.deepEqual(buildCandles([{ time: 1, value: Number.NaN }], 60), []);
    assert.deepEqual(buildCandles([{ time: 1, value: 10 }], { id: "invalid", label: "invalid", seconds: 0 }), []);
  });
});
