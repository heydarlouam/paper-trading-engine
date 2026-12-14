import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { buildTradeCycles } from "../src/lib/trades.ts";
import type { Fill } from "../src/lib/types.ts";

function fill(
  id: string,
  side: "BUY" | "SELL",
  quantity: string,
  executed_at_ns: number,
  position_id: string | null = "position-1",
): Fill {
  return {
    id,
    order_id: "order-" + id,
    symbol: "BTCUSD",
    side,
    price: "100",
    quantity,
    fees: "0.40",
    executed_at_ns,
    position_id,
  };
}

describe("buildTradeCycles", () => {
  it("groups a long entry and exit into one completed trade", () => {
    const cycles = buildTradeCycles([
      fill("exit", "SELL", "0.08", 200),
      fill("entry", "BUY", "0.08", 100),
    ]);
    assert.equal(cycles.length, 1);
    assert.equal(cycles[0].side, "BUY");
    assert.equal(cycles[0].entryQuantity, "0.08");
    assert.equal(cycles[0].openedAtNs, 100);
    assert.equal(cycles[0].closedAtNs, 200);
    assert.equal(cycles[0].fills.length, 2);
  });

  it("groups a short lifecycle and exact partial exits", () => {
    const cycles = buildTradeCycles([
      fill("open-a", "SELL", "0.10", 100),
      fill("close-a", "BUY", "0.04", 200),
      fill("close-b", "BUY", "0.06", 300),
    ]);
    assert.equal(cycles.length, 1);
    assert.equal(cycles[0].side, "SELL");
    assert.equal(cycles[0].entryQuantity, "0.1");
    assert.equal(cycles[0].fills.length, 3);
  });

  it("collapses partial entry and exit executions into one VWAP entry and exit", () => {
    const cycles = buildTradeCycles([
      { ...fill("entry-a", "BUY", "0.10", 100), price: "100" },
      { ...fill("entry-b", "BUY", "0.10", 110), price: "110" },
      { ...fill("exit", "SELL", "0.20", 200), price: "120" },
    ]);
    assert.equal(cycles.length, 1);
    assert.equal(cycles[0].entryQuantity, "0.2");
    assert.equal(cycles[0].exitQuantity, "0.2");
    assert.equal(cycles[0].entryPrice, "105");
    assert.equal(cycles[0].exitPrice, "120");
  });

  it("does not mark an open or partially closed position as completed", () => {
    assert.equal(buildTradeCycles([
      fill("open", "BUY", "0.10", 100),
      fill("partial-close", "SELL", "0.04", 200),
    ]).length, 0);
  });

  it("does not guess how to group fills without a position id", () => {
    assert.equal(buildTradeCycles([
      fill("buy", "BUY", "0.08", 100, null),
      fill("sell", "SELL", "0.08", 200, null),
    ]).length, 0);
  });

  it("keeps independent hedge positions separate", () => {
    const cycles = buildTradeCycles([
      fill("long-open", "BUY", "0.08", 100, "long-1"),
      fill("short-open", "SELL", "0.03", 110, "short-1"),
      fill("long-close", "SELL", "0.08", 200, "long-1"),
      fill("short-close", "BUY", "0.03", 210, "short-1"),
    ]);
    assert.equal(cycles.length, 2);
    assert.deepEqual(cycles.map((trade) => trade.positionId).sort(), ["long-1", "short-1"]);
  });
});
