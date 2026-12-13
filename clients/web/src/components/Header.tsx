/**
 * The top bar: what you are looking at, and whether you can trust it.
 *
 * The health block is the part that matters. A market-data feed that has silently
 * stopped looks identical to a quiet market from every other angle — the last price
 * just stays where it is, and every valuation downstream keeps using it. So the
 * connection state, the feed name, and the count of stale symbols are on screen at all
 * times rather than behind a settings page.
 */

import { useEffect, useState } from "react";
import { useStore } from "../store";
import { money, price as fmtPrice, relativeAge } from "../lib/format";
import { Badge, Button } from "./ui";

const STREAM_TONE: Record<string, { tone: string; icon: string; label: string }> = {
  open: { tone: "good", icon: "●", label: "Live" },
  connecting: { tone: "warning", icon: "◐", label: "Connecting" },
  reconnecting: { tone: "warning", icon: "◐", label: "Reconnecting" },
  failed: { tone: "critical", icon: "■", label: "Offline" },
  idle: { tone: "neutral", icon: "○", label: "Idle" },
};

function CvdToggle() {
  const [safe, setSafe] = useState(
    () => document.documentElement.getAttribute("data-cvd") === "safe",
  );

  useEffect(() => {
    document.documentElement.setAttribute("data-cvd", safe ? "safe" : "default");
    try {
      localStorage.setItem("tengine.cvd", safe ? "safe" : "default");
    } catch {
      /* a private window; the choice just will not survive a reload */
    }
  }, [safe]);

  return (
    <button
      type="button"
      onClick={() => setSafe((current) => !current)}
      title={
        safe
          ? "Colour-blind safe palette: blue and red, which separate cleanly under every simulated deficiency. Click to return to the market convention."
          : "Market convention: green and red, which a deuteranope cannot reliably tell apart. Click for the blue/red pair instead."
      }
      className="flex items-center gap-1.5 rounded border border-hairline px-2 py-1 text-[11px] text-ink-3 transition-colors hover:border-edge hover:text-ink-2"
    >
      <span
        aria-hidden="true"
        className="h-2 w-2 rounded-full"
        style={{ background: "var(--dir-up)" }}
      />
      <span
        aria-hidden="true"
        className="h-2 w-2 rounded-full"
        style={{ background: "var(--dir-down)" }}
      />
      {safe ? "CVD-safe" : "Classic"}
    </button>
  );
}

export function Header() {
  const symbol = useStore((state) => state.symbol);
  const setSymbol = useStore((state) => state.setSymbol);
  const instruments = useStore((state) => state.instruments);
  const accounts = useStore((state) => state.accounts);
  const accountId = useStore((state) => state.accountId);
  const setAccount = useStore((state) => state.setAccount);
  const balances = useStore((state) => state.balances);
  const quote = useStore((state) => state.quote);
  const status = useStore((state) => state.status);
  const lastEventAt = useStore((state) => state.lastEventAt);
  const health = useStore((state) => state.health);
  const signOut = useStore((state) => state.signOut);

  const stream = STREAM_TONE[status] ?? STREAM_TONE.idle!;
  const stale = health?.market_data.stale_symbols.length ?? 0;
  const symbolStale = health?.market_data.stale_symbols.includes(symbol) ?? false;

  return (
    <header className="flex shrink-0 flex-wrap items-center gap-3 border-b border-hairline bg-surface px-4 py-2">
      <div className="flex items-center gap-2">
        <svg viewBox="0 0 32 32" className="h-6 w-6" aria-hidden="true">
          <rect width="32" height="32" rx="7" fill="var(--color-raised)" />
          <path
            d="M5 22 L12 13 L18 18 L27 7"
            fill="none"
            stroke="var(--color-accent)"
            strokeWidth="2.6"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
        <span className="text-[13px] font-semibold tracking-tight">tengine</span>
      </div>

      <div className="flex items-center gap-1 rounded border border-hairline bg-plane p-0.5">
        {instruments.map((instrument) => (
          <button
            key={instrument.id}
            type="button"
            onClick={() => setSymbol(instrument.symbol)}
            className={`rounded px-2 py-1 text-[12px] font-medium transition-colors ${
              instrument.symbol === symbol
                ? "bg-raised text-ink"
                : "text-ink-3 hover:bg-raised/60 hover:text-ink-2"
            }`}
          >
            {instrument.symbol}
          </button>
        ))}
      </div>

      <div className="ml-auto flex flex-wrap items-center gap-3">
        {balances && (
          <div className="flex items-baseline gap-1.5">
            <span className="text-[10px] tracking-[0.08em] text-ink-3 uppercase">Equity</span>
            <span className="tnum text-[14px] font-medium">{money(balances.equity)}</span>
          </div>
        )}

        <div
          title={
            symbolStale
              ? "Last known quote only. This symbol is stale and the quote is not executable."
              : "External executable Bid and Ask quote."
          }
          className="flex items-center gap-3 rounded border border-hairline bg-plane px-2.5 py-1"
        >
          {symbolStale && (
            <span className="text-[9px] font-semibold tracking-wide text-amber-400">STALE</span>
          )}
          <div className="flex items-baseline gap-1.5">
            <span className="text-[10px] tracking-[0.08em] text-ink-3 uppercase">Bid</span>
            <span className="tnum text-[12px] font-medium text-rose-400">
              {quote?.bid ? fmtPrice(quote.bid) : "—"}
            </span>
          </div>
          <div className="flex items-baseline gap-1.5">
            <span className="text-[10px] tracking-[0.08em] text-ink-3 uppercase">Ask</span>
            <span className="tnum text-[12px] font-medium text-emerald-400">
              {quote?.ask ? fmtPrice(quote.ask) : "—"}
            </span>
          </div>
        </div>

        {health && (
          <Badge
            tone={health.market_data.connected ? "neutral" : stale > 0 ? "warning" : "neutral"}
            title={`Feed: ${health.market_data.feed} · ${health.market_data.frames} frames · ${health.market_data.reconnects} reconnects${stale > 0 ? ` · ${stale} stale symbol(s)` : ""}`}
          >
            feed {health.market_data.feed}
            {stale > 0 ? ` · ${stale} stale` : ""}
          </Badge>
        )}

        <Badge
          tone={stream.tone}
          icon={stream.icon}
          title={`Event stream ${status}. Last event ${relativeAge(lastEventAt)}.`}
        >
          {stream.label}
        </Badge>

        <CvdToggle />

        {accounts.length > 1 && (
          <select
            value={accountId ?? ""}
            onChange={(event) => setAccount(event.target.value)}
            className="rounded border border-hairline bg-plane px-2 py-1 text-[12px] text-ink-2"
          >
            {accounts.map((account) => (
              <option key={account.id} value={account.id}>
                {account.name} · {account.mode.toLowerCase()}
              </option>
            ))}
          </select>
        )}

        <Button variant="ghost" onClick={signOut}>
          Sign out
        </Button>
      </div>
    </header>
  );
}
