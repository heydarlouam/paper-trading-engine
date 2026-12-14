/**
 * Application state.
 *
 * One store, because every panel here is a view of the same three things: what the
 * market is doing, what this account owns, and what the engine has just done. Splitting
 * that across contexts would mean deciding, per panel, which copy of the truth it reads.
 *
 * The update model is deliberately mixed, and the split follows what each kind of data
 * actually is:
 *
 *   - **Pushed.** Executable Bid/Ask quotes and informational last-trade prints arrive
 *     on the WebSocket. The chart plots quote midpoint only; last trade stays separate.
 *   - **Invalidated.** Orders, fills, positions and balances are *projections* the
 *     server owns. An event says one changed; the client re-reads it rather than trying
 *     to apply the same state transition a second time.
 *   - **Fetched.** The latest quote is loaded when the app starts or the instrument
 *     changes; feed health is refreshed independently.
 *
 * Refreshes are coalesced so a burst of structural order events costs one portfolio
 * reload, not one request per event.
 */

import { create } from "zustand";
import {
  api,
  ApiError,
  currentToken,
  isSignedIn,
  signOut as clearSession,
  type MarketQuote,
} from "./lib/api";
import { EventStream, type StreamStatus } from "./lib/ws";
import { mergeValuation, valuationPatch } from "./lib/valuation";
import type {
  Account,
  Balances,
  Fill,
  Health,
  Instrument,
  Metrics,
  Order,
  Position,
  Risk,
  Side,
  StreamEvent,
  TradeResult,
} from "./lib/types";

const MAX_SERIES = 2_000;

export interface PricePoint {
  /** Seconds since the epoch: the unit the chart's time axis wants. */
  time: number;
  value: number;
}

export interface Marker {
  time: number;
  side: Side;
  price: string;
  quantity: string;
}

interface State {
  ready: boolean;
  signedIn: boolean;
  error: string | null;

  accounts: Account[];
  accountId: string | null;
  instruments: Instrument[];
  symbol: string;

  quote: MarketQuote | null;
  lastTrade: string | null;
  series: PricePoint[];
  /** This account's own executions, plotted on the chart. */
  markers: Marker[];

  balances: Balances | null;
  positions: Position[];
  orders: Order[];
  fills: Fill[];
  tradeResults: TradeResult[];
  risk: Risk | null;
  metrics: Metrics | null;
  health: Health | null;

  status: StreamStatus;
  statusDetail: string | null;
  lastEventAt: number | null;
  /** Changes only when account funding or administrative balance events arrive. */
  financialRevision: number;

  bootstrap: () => Promise<void>;
  setSymbol: (symbol: string) => void;
  setAccount: (accountId: string) => void;
  refreshPortfolio: () => Promise<void>;
  refreshQuote: () => Promise<void>;
  refreshHealth: () => Promise<void>;
  signOut: () => void;
  dismissError: () => void;
  raise: (message: string) => void;
}

let stream: EventStream | null = null;
let portfolioTimer: number | null = null;

export const useStore = create<State>((set, get) => {
  /**
   * Coalesce a burst of events into one reload. A cross produces a print and two
   * fills in a single engine step; without this the panel would fetch three times and
   * render three intermediate states of the same moment.
   */
  const invalidatePortfolio = () => {
    if (portfolioTimer !== null) return;
    portfolioTimer = window.setTimeout(() => {
      portfolioTimer = null;
      void get().refreshPortfolio();
    }, 120);
  };

  const pushPrice = (tsNs: number, value: number) => {
    if (!Number.isFinite(value)) return;
    const time = Math.floor(tsNs / 1_000_000_000);
    set((state) => {
      const series = state.series;
      const last = series[series.length - 1];
      // The chart's time axis is monotonic, so a point at or before the last one
      // replaces it rather than being appended. An out-of-order arrival is dropped.
      if (last && time < last.time) return {};
      if (last && time === last.time) {
        return { series: [...series.slice(0, -1), { time, value }] };
      }
      const next = [...series, { time, value }];
      return { series: next.length > MAX_SERIES ? next.slice(-MAX_SERIES) : next };
    });
  };

  const text = (payload: StreamEvent["payload"], key: string): string | null => {
    const value = payload[key];
    return typeof value === "string" ? value : null;
  };

  const number = (payload: StreamEvent["payload"], key: string): number | null => {
    const value = payload[key];
    return typeof value === "number" ? value : null;
  };

  const handle = (event: StreamEvent) => {
    const { payload } = event;
    const ts = number(payload, "ts_ns") ?? Date.now() * 1_000_000;
    const symbol = get().symbol;
    const mine = text(payload, "instrument_id") === symbol;

    set({ lastEventAt: Date.now() });

    switch (event.event_type) {
      case "market.quote": {
        if (!mine) return;
        const bidText = text(payload, "bid");
        const askText = text(payload, "ask");
        const bid = Number(bidText);
        const ask = Number(askText);
        if (bidText !== null && askText !== null && Number.isFinite(bid) && Number.isFinite(ask)) {
          set({
            quote: {
              symbol,
              bid: bidText,
              ask: askText,
              bid_size: text(payload, "bid_size"),
              ask_size: text(payload, "ask_size"),
              ts_ns: String(ts),
            },
          });
          pushPrice(ts, (bid + ask) / 2);
        }
        return;
      }

      case "market.trade": {
        if (!mine) return;
        const price = text(payload, "price");
        if (price !== null) set({ lastTrade: price });
        return;
      }

      case "order.filled": {
        const price = text(payload, "price");
        if (mine && price !== null) {
          set((state) => ({
            markers: [
              ...state.markers,
              {
                time: Math.floor(ts / 1_000_000_000),
                side: (text(payload, "side") as Side) ?? "BUY",
                price,
                quantity: text(payload, "quantity") ?? "0",
              },
            ].slice(-200),
          }));
        }
        invalidatePortfolio();
        return;
      }

      case "order.accepted":
      case "order.canceled":
      case "order.cancel_rejected":
      case "order.triggered":
        invalidatePortfolio();
        return;

      case "funds.deposited":
      case "funds.withdrawn":
      case "funds.admin_adjusted":
        set((state) => ({ financialRevision: state.financialRevision + 1 }));
        invalidatePortfolio();
        return;

      case "order.rejected":
      case "order.risk_rejected": {
        const reason = text(payload, "reason");
        if (reason) set({ error: reason });
        invalidatePortfolio();
        return;
      }

      case "margin.status_changed": {
        const to = text(payload, "current");
        if (to && to !== "HEALTHY") set({ error: `Margin status: ${to.replace("_", " ")}` });
        invalidatePortfolio();
        return;
      }

      case "account.valuation_updated": {
        // This payload is private to the owning tenant. The fields and their null rules
        // live in lib/valuation.ts, so they can be tested without a socket.
        const patch = valuationPatch(payload);
        if (!patch || patch.accountId !== get().accountId) return;
        set((state) => mergeValuation(state.balances, state.risk, patch));
        return;
      }

      default:
        return;
    }
  };

  const connect = () => {
    const token = currentToken();
    if (!token) return;
    stream?.stop();
    stream = new EventStream(token, {
      onEvent: handle,
      onStatus: (status, detail) => set({ status, statusDetail: detail ?? null }),
    });
    stream.start();
  };

  return {
    ready: false,
    signedIn: isSignedIn(),
    error: null,

    accounts: [],
    accountId: null,
    instruments: [],
    symbol: "AAPL",

    quote: null,
    lastTrade: null,
    series: [],
    markers: [],

    balances: null,
    positions: [],
    orders: [],
    fills: [],
    tradeResults: [],
    risk: null,
    metrics: null,
    health: null,

    status: "idle",
    statusDetail: null,
    lastEventAt: null,
    financialRevision: 0,

    async bootstrap() {
      if (!isSignedIn()) {
        set({ ready: true, signedIn: false });
        return;
      }
      try {
        const [accounts, instruments] = await Promise.all([api.accounts(), api.instruments()]);
        const accountId = accounts[0]?.id ?? null;
        const symbol = instruments.find((i) => i.symbol === get().symbol)?.symbol
          ?? instruments[0]?.symbol
          ?? "AAPL";

        set({ accounts, instruments, accountId, symbol, signedIn: true, ready: true });
        connect();
        await Promise.all([get().refreshPortfolio(), get().refreshQuote(), get().refreshHealth()]);
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) {
          clearSession();
          set({ ready: true, signedIn: false });
          return;
        }
        set({ ready: true, error: error instanceof Error ? error.message : String(error) });
      }
    },

    setSymbol(symbol) {
      if (symbol === get().symbol) return;
      // Quote, last trade, chart and markers are instrument-specific.
      set({ symbol, series: [], markers: [], quote: null, lastTrade: null });
      void get().refreshQuote();
    },

    setAccount(accountId) {
      set({ accountId });
      void get().refreshPortfolio();
    },

    async refreshPortfolio() {
      const accountId = get().accountId;
      if (!accountId) return;
      try {
        const [balances, positions, orders, fills, tradeResults, risk, metrics] = await Promise.all([
          api.balances(accountId),
          api.positions(accountId),
          api.orders({ accountId }),
          api.fills(accountId, 500),
          api.tradeResults(accountId),
          api.risk(accountId),
          api.metrics(accountId),
        ]);
        // A fast account switch can leave an older request in flight. Never let its
        // response overwrite the portfolio belonging to the newly selected account.
        if (get().accountId !== accountId) return;
        set({ balances, positions, orders, fills, tradeResults, risk, metrics });
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) return;
        set({ error: error instanceof Error ? error.message : String(error) });
      }
    },

    async refreshQuote() {
      const symbol = get().symbol;
      try {
        const quote = await api.quote(symbol);
        // A slow response for the previously selected instrument must not replace
        // the quote for the instrument the trader is viewing now.
        if (get().symbol !== symbol) return;
        set({ quote });
        if (quote.bid !== null && quote.ask !== null && quote.ts_ns !== null) {
          const bid = Number(quote.bid);
          const ask = Number(quote.ask);
          const ts = Number(quote.ts_ns);
          if (Number.isFinite(bid) && Number.isFinite(ask) && Number.isFinite(ts)) {
            pushPrice(ts, (bid + ask) / 2);
          }
        }
      } catch {
        // The feed may not have published a quote yet. Header shows unavailable sides.
      }
    },

    async refreshHealth() {
      try {
        set({ health: await api.health() });
      } catch {
        /* as above */
      }
    },

    signOut() {
      stream?.stop();
      stream = null;
      clearSession();
      set({
        signedIn: false,
        accounts: [],
        accountId: null,
        balances: null,
        positions: [],
        orders: [],
        fills: [],
        tradeResults: [],
        risk: null,
        metrics: null,
        series: [],
        markers: [],
        quote: null,
        lastTrade: null,
        status: "idle",
        financialRevision: 0,
      });
    },

    dismissError: () => set({ error: null }),
    raise: (message) => set({ error: message }),
  };
});
