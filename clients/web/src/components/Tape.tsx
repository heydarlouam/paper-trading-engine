/**
 * The tape.
 *
 * Every print for the selected instrument, newest first, with where it came from.
 * A row marked `cross` is two accounts of this system trading with each other; an
 * unmarked one came from the outside market. That distinction is the point of the
 * panel — it is the difference between a simulator filling you against recorded history
 * and a venue matching you against a counterparty.
 *
 * The tape carries no account: the backend's `TradeExecuted` event has no such field,
 * by design, because it is broadcast to every connected socket.
 */

import { useStore } from "../store";
import { clockTime, price as fmtPrice, quantity as fmtQuantity } from "../lib/format";
import { Badge, Empty, Panel } from "./ui";

export function Tape() {
  const tape = useStore((state) => state.tape);
  const symbol = useStore((state) => state.symbol);
  const crosses = tape.filter((print) => print.origin === "book").length;

  return (
    <Panel
      title="Tape"
      hint={symbol}
      className="h-full min-h-0"
      actions={
        crosses > 0 ? (
          <Badge tone="accent" title="Prints that came from two users crossing in the book">
            {crosses} cross{crosses === 1 ? "" : "es"}
          </Badge>
        ) : null
      }
    >
      {tape.length === 0 ? (
        <Empty>No prints yet on this instrument.</Empty>
      ) : (
        <table className="w-full">
          <thead className="sticky top-0 bg-surface">
            <tr className="text-[10px] tracking-[0.06em] text-ink-3 uppercase">
              <th className="px-3 py-1 text-left font-medium">Time</th>
              <th className="px-3 py-1 text-right font-medium">Price</th>
              <th className="px-3 py-1 text-right font-medium">Size</th>
              <th className="px-3 py-1 text-right font-medium">Source</th>
            </tr>
          </thead>
          <tbody>
            {tape.map((print) => (
              <tr key={print.id} className="row-in border-t border-hairline/60">
                <td className="tnum px-3 py-1 text-[11px] text-ink-3">{clockTime(print.ts_ns)}</td>
                <td
                  className="tnum px-3 py-1 text-right text-[12px] font-medium"
                  style={{
                    color:
                      print.side === "BUY"
                        ? "var(--dir-up)"
                        : print.side === "SELL"
                          ? "var(--dir-down)"
                          : "var(--color-ink-2)",
                  }}
                >
                  {/* The aggressor's direction is spelled out, so the colour is a
                      reinforcement rather than the only carrier. */}
                  {print.side === "BUY" ? "▲ " : print.side === "SELL" ? "▼ " : ""}
                  {fmtPrice(print.price)}
                </td>
                <td className="tnum px-3 py-1 text-right text-[12px] text-ink-2">
                  {fmtQuantity(print.quantity)}
                </td>
                <td className="px-3 py-1 text-right">
                  <span
                    className={`text-[10px] tracking-[0.05em] uppercase ${
                      print.origin === "book" ? "text-accent" : "text-ink-3"
                    }`}
                    title={
                      print.origin === "book"
                        ? "Two accounts of this system crossed in the order book"
                        : "A print from the outside market feed"
                    }
                  >
                    {print.origin === "book" ? "cross" : "market"}
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Panel>
  );
}
