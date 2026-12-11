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
 *   - **Pushed.** Prices and the tape arrive on the WebSocket and are folded straight
 *     in. They are a stream by nature and polling them would be strictly worse.
 *   - **Invalidated.** Orders, fills, positions and balances are *projections* the
 *     server owns. An event says one changed; the client re-reads it rather than trying
 *     to apply the same state transition a second time. Reimplementing the engine's
 *     bookkeeping in TypeScript to save a round trip is how two systems end up
 *     disagreeing about a position, and only one of them has a ledger behind it.
 *   - **Polled.** Book depth and feed health, on a slow timer, because neither has an
 *     event that announces every change worth seeing.
 *
 * Refreshes are coalesced: a cross emits a print and two fills in one step, and three
 * events arriving together should cost one reload, not three.
 */

import { create } from "zustand";
import { api, ApiError, currentToken, isSignedIn, signOut as clearSession } from "./lib/api";
import { EventStream, type StreamStatus } from "./lib/ws";
import type {
  Account,
  Balances,
  Book,
  Fill,
  Health,
  Instrument,
  Metrics,
  Order,
  Position,
  Risk,
  Side,
  StreamEvent,
  TapePrint,
} from "./lib/types";

const MAX_TAPE = 80;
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

  book: Book | null;
  tape: TapePrint[];
  series: PricePoint[];
  /** This account's own executions, plotted on the chart. */
  markers: Marker[];

  balances: Balances | null;
  positions: Position[];
  orders: Order[];
  fills: Fill[];
  risk: Risk | null;
  metrics: Metrics | null;
  health: Health | null;

  status: StreamStatus;
  statusDetail: string | null;
  lastEventAt: number | null;

  bootstrap: () => Promise<void>;
  setSymbol: (symbol: string) => void;
  setAccount: (accountId: string) => void;
  refreshPortfolio: () => Promise<void>;
  refreshBook: () => Promise<void>;
  refreshHealth: () => Promise<void>;
  signOut: () => void;
  dismissError: () => void;
  raise: (message: string) => void;
}

let stream: EventStream | null = null;
let portfolioTimer: number | null = null;
let bookTimer: number | null = null;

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

  const invalidateBook = () => {
    if (bookTimer !== null) return;
    bookTimer = window.setTimeout(() => {
      bookTimer = null;
      void get().refreshBook();
    }, 150);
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

  const pushPrint = (print: TapePrint) => {
    set((state) => ({ tape: [print, ...state.tape].slice(0, MAX_TAPE) }));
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
        const bid = Number(text(payload, "bid"));
        const ask = Number(text(payload, "ask"));
        if (Number.isFinite(bid) && Number.isFinite(ask)) pushPrice(ts, (bid + ask) / 2);
        // Deliberately no book refetch. A quote is the *outside* market and cannot
        // change the internal book — only orders and crosses do. A busy feed would
        // otherwise drive several depth requests a second to learn nothing, and the
        // quote block in the ladder is covered by the slow poll.
        return;
      }

      case "market.trade": {
        if (!mine) return;
        const price = text(payload, "price");
        if (price === null) return;
        pushPrice(ts, Number(price));
        pushPrint({
          id: `m-${ts}-${price}`,
          ts_ns: ts,
          price,
          quantity: text(payload, "size") ?? "0",
          side: null,
          origin: "market",
        });
        return;
      }

      case "market.trade_executed": {
        // A cross between two users of this system. It is the one print that proves the
        // matching engine is doing something, so the tape marks it as such.
        if (!mine) return;
        const price = text(payload, "price");
        if (price === null) return;
        pushPrice(ts, Number(price));
        pushPrint({
          id: text(payload, "trade_id") ?? `b-${ts}`,
          ts_ns: ts,
          price,
          quantity: text(payload, "quantity") ?? "0",
          side: (text(payload, "aggressor") as Side | null) ?? null,
          origin: "book",
        });
        invalidateBook();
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
        invalidateBook();
        return;
      }

      case "order.accepted":
      case "order.canceled":
      case "order.cancel_rejected":
      case "order.triggered":
      case "funds.deposited":
      case "option.settled":
        invalidatePortfolio();
        invalidateBook();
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
        // This payload is private to the owning tenant. Apply exact decimal strings
        // from the server; the browser never reimplements ledger or margin arithmetic.
        const accountId = text(payload, "account_id");
        if (!accountId || accountId !== get().accountId) return;
        const cash = text(payload, "cash");
        const equity = text(payload, "equity");
        const unrealized = text(payload, "unrealized_pnl");
        const realized = text(payload, "realized_pnl");
        const fees = text(payload, "fees");
        const requirement = text(payload, "maintenance_requirement");
        const excess = text(payload, "excess");
        const deficiency = text(payload, "deficiency");
        const ratio = number(payload, "margin_ratio_bps");
        const stale = payload.stale_marks;
        const pendingMargin = text(payload, "pending_margin");
        const pendingCash = text(payload, "pending_cash");
        set((state) => ({
          balances: state.balances
            ? {
                ...state.balances,
                ...(cash !== null ? { cash } : {}),
                ...(equity !== null ? { equity } : {}),
                ...(unrealized !== null ? { unrealized_pnl: unrealized } : {}),
                ...(realized !== null ? { realized_pnl: realized } : {}),
                ...(fees !== null ? { fees } : {}),
              }
            : state.balances,
          risk: state.risk
            ? {
                ...state.risk,
                ...(equity !== null ? { equity } : {}),
                ...(requirement !== null ? { maintenance_requirement: requirement } : {}),
                ...(excess !== null ? { excess } : {}),
                ...(deficiency !== null ? { deficiency } : {}),
                ...(ratio !== null ? { margin_ratio_bps: ratio } : {}),
                ...(typeof stale === "boolean" ? { stale_marks: stale } : {}),
                ...(pendingMargin !== null ? { pending_margin: pendingMargin } : {}),
                ...(pendingCash !== null ? { pending_cash: pendingCash } : {}),
              }
            : state.risk,
        }));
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

    book: null,
    tape: [],
    series: [],
    markers: [],

    balances: null,
    positions: [],
    orders: [],
    fills: [],
    risk: null,
    metrics: null,
    health: null,

    status: "idle",
    statusDetail: null,
    lastEventAt: null,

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
        await Promise.all([get().refreshPortfolio(), get().refreshBook(), get().refreshHealth()]);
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
      // The chart, tape and markers are all per-instrument, so switching starts them
      // over rather than mixing two instruments' prices into one line.
      set({ symbol, series: [], tape: [], markers: [], book: null });
      void get().refreshBook();
    },

    setAccount(accountId) {
      set({ accountId });
      void get().refreshPortfolio();
    },

    async refreshPortfolio() {
      const accountId = get().accountId;
      if (!accountId) return;
      try {
        const [balances, positions, orders, fills, risk, metrics] = await Promise.all([
          api.balances(accountId),
          api.positions(),
          api.orders(),
          api.fills(),
          api.risk(accountId),
          api.metrics(accountId),
        ]);
        set({ balances, positions, orders, fills, risk, metrics });
      } catch (error) {
        if (error instanceof ApiError && error.status === 401) return;
        set({ error: error instanceof Error ? error.message : String(error) });
      }
    },

    async refreshBook() {
      try {
        set({ book: await api.book(get().symbol) });
      } catch {
        // A book that cannot be fetched is not worth a banner: the panel shows its own
        // empty state, and the next poll is a second away.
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
        risk: null,
        metrics: null,
        series: [],
        tape: [],
        markers: [],
        book: null,
        status: "idle",
      });
    },

    dismissError: () => set({ error: null }),
    raise: (message) => set({ error: message }),
  };
});
