/**
 * The order book.
 *
 * This is the panel the matching engine exists to make visible. Without it a cross
 * between two users looks exactly like any other fill in a blotter, and the whole of
 * Phase 7 is invisible.
 *
 * Two liquidity sources are shown, and deliberately not merged into one ladder. The
 * **book** is other users' resting orders: they can be traded with immediately, at
 * their price, with no slippage. The **quote** is the outside market: it fills working
 * orders on its own schedule and charges the spread. Merging them into a single ladder
 * would suggest a depth that behaves uniformly, and it does not.
 *
 * Direction is carried by three channels, never by colour alone: asks sit above bids
 * with a labelled spread between them, each side is named, and the depth bars grow
 * from opposite edges.
 */

import { useStore } from "../store";
import type { DepthLevel } from "../lib/types";
import { price as fmtPrice, quantity as fmtQuantity } from "../lib/format";
import { Empty, Panel } from "./ui";

function widestLevel(levels: DepthLevel[]): number {
  return levels.reduce((widest, level) => Math.max(widest, Number(level.quantity) || 0), 0);
}

function Row({
  level,
  peak,
  side,
  onPick,
}: {
  level: DepthLevel;
  peak: number;
  side: "bid" | "ask";
  onPick: (price: string) => void;
}) {
  const size = Number(level.quantity) || 0;
  const share = peak > 0 ? Math.max(2, (size / peak) * 100) : 0;
  const colour = side === "bid" ? "var(--dir-up)" : "var(--dir-down)";
  const wash = side === "bid" ? "var(--dir-up-wash)" : "var(--dir-down-wash)";

  return (
    <button
      type="button"
      onClick={() => onPick(level.price)}
      title={`${side === "bid" ? "Bid" : "Offer"} ${fmtPrice(level.price)} · ${fmtQuantity(level.quantity)} across ${level.orders} order${level.orders === 1 ? "" : "s"} — click to use this price`}
      className="relative grid w-full grid-cols-[1fr_auto_2.5rem] items-center gap-2 px-3 py-[3px] text-left hover:bg-white/5"
    >
      <span
        aria-hidden="true"
        className="absolute inset-y-[1px] rounded-[2px]"
        style={{
          background: wash,
          width: `${share}%`,
          // Bids fill from the left and asks from the right, so the two sides read as
          // opposing pressure rather than as one stack in two colours.
          left: side === "bid" ? 0 : undefined,
          right: side === "ask" ? 0 : undefined,
        }}
      />
      <span className="tnum relative text-[12px] font-medium" style={{ color: colour }}>
        {fmtPrice(level.price)}
      </span>
      <span className="tnum relative text-[12px] text-ink-2">{fmtQuantity(level.quantity)}</span>
      <span className="tnum relative text-right text-[11px] text-ink-3">×{level.orders}</span>
    </button>
  );
}

export function DepthLadder({ onPickPrice }: { onPickPrice: (price: string) => void }) {
  const book = useStore((state) => state.book);
  const symbol = useStore((state) => state.symbol);

  const bids = book?.bids ?? [];
  const asks = book?.asks ?? [];
  // One scale across both sides: separate scales would make a thin side look as deep as
  // a heavy one, which is the opposite of what a ladder is for.
  const peak = Math.max(widestLevel(bids), widestLevel(asks));

  const bestBid = bids[0] ? Number(bids[0].price) : null;
  const bestAsk = asks[0] ? Number(asks[0].price) : null;
  const spread = bestBid !== null && bestAsk !== null ? bestAsk - bestBid : null;

  return (
    <Panel
      title="Order book"
      hint={symbol}
      className="h-full min-h-0"
      bodyClassName="flex flex-col"
      actions={
        <span className="text-[10px] tracking-[0.06em] text-ink-3 uppercase">users</span>
      }
    >
      {bids.length === 0 && asks.length === 0 ? (
        <Empty>
          Nothing resting. The book fills when accounts place limit orders — including
          yours.
        </Empty>
      ) : (
        <div className="flex flex-1 flex-col justify-center py-1">
          <div className="grid grid-cols-[1fr_auto_2.5rem] gap-2 px-3 pb-1 text-[10px] tracking-[0.06em] text-ink-3 uppercase">
            <span>Offers</span>
            <span>Size</span>
            <span className="text-right">Ord</span>
          </div>

          <div className="flex flex-col-reverse">
            {asks.map((level) => (
              <Row key={`a${level.price}`} level={level} peak={peak} side="ask" onPick={onPickPrice} />
            ))}
          </div>

          <div className="my-1 flex items-center justify-between border-y border-hairline bg-plane/60 px-3 py-1">
            <span className="text-[10px] tracking-[0.06em] text-ink-3 uppercase">Spread</span>
            <span className="tnum text-[12px] text-ink-2">
              {spread === null ? "—" : fmtPrice(String(spread))}
            </span>
          </div>

          <div className="flex flex-col">
            {bids.map((level) => (
              <Row key={`b${level.price}`} level={level} peak={peak} side="bid" onPick={onPickPrice} />
            ))}
          </div>

          <div className="grid grid-cols-[1fr_auto_2.5rem] gap-2 px-3 pt-1 text-[10px] tracking-[0.06em] text-ink-3 uppercase">
            <span>Bids</span>
            <span />
            <span />
          </div>
        </div>
      )}

      <div className="shrink-0 border-t border-hairline px-3 py-2">
        <div className="mb-1 text-[10px] tracking-[0.06em] text-ink-3 uppercase">
          Outside market
        </div>
        {book?.quote_bid && book.quote_ask ? (
          <div className="tnum grid grid-cols-2 gap-2 text-[12px]">
            <div className="flex items-baseline justify-between gap-2">
              <span style={{ color: "var(--dir-up)" }}>{fmtPrice(book.quote_bid)}</span>
              <span className="text-ink-3">{fmtQuantity(book.quote_bid_size)}</span>
            </div>
            <div className="flex items-baseline justify-between gap-2">
              <span className="text-ink-3">{fmtQuantity(book.quote_ask_size)}</span>
              <span style={{ color: "var(--dir-down)" }}>{fmtPrice(book.quote_ask)}</span>
            </div>
          </div>
        ) : (
          <div className="text-[12px] text-ink-3">
            No quote. Uncapped orders will not cross without one.
          </div>
        )}
      </div>
    </Panel>
  );
}
