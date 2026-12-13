/**
 * The API's shapes, mirrored.
 *
 * Every monetary field is a `string`, everywhere, and that is not laziness. The
 * backend keeps money as fixed-point integers at scale 9 and encodes it as an exact
 * decimal string precisely so it never becomes a float; `JSON.parse` turns a JSON
 * number into a float, so typing these as `number` here would undo the whole
 * fixed-point discipline at the last step. They are parsed for display only, in
 * `format.ts`, and never for arithmetic that matters.
 *
 * Ratios (Sharpe, drawdown, Greeks) are genuinely numbers: they are dimensionless
 * statistics over inputs that are already estimates, so there is no exact decimal
 * being lost.
 */

export type Side = "BUY" | "SELL";
export type OrderType = "MARKET" | "LIMIT" | "STOP" | "STOP_LIMIT";
export type TimeInForce = "DAY" | "GTC" | "IOC" | "FOK";

export interface Tokens {
  access_token: string;
  refresh_token: string;
  token_type: string;
}

export interface User {
  id: string;
  email: string;
  is_admin: boolean;
  is_active: boolean;
  created_at_ns: number;
}

export interface Account {
  id: string;
  name: string;
  base_currency: string;
  mode: string;
}

export interface Instrument {
  id: string;
  symbol: string;
  asset_class: string;
  multiplier: number;
  min_size: string;
  max_size: string;
  step_size: string;
  price_precision: number;
  contract_size: string;
}

export interface Balances {
  account_id: string;
  balance: string;
  cash: string;
  securities: string;
  securities_sold_short: string;
  realized_pnl: string;
  fees: string;
  opening_balance: string;
  admin_adjustments: string;
  withdrawals: string;
  equity: string;
  unrealized_pnl: string;
}

export interface Position {
  position_id: string;
  account_id: string;
  symbol: string;
  quantity: string;
  cost_basis: string;
  average_cost: string;
  realized_pnl: string;
  unrealized_pnl: string | null;
  mark: string | null;
}

export interface Order {
  id: string;
  account_id: string;
  symbol: string;
  side: Side;
  order_type: OrderType;
  time_in_force: TimeInForce;
  status: string;
  quantity: string;
  filled_quantity: string;
  leaves_quantity: string;
  limit_price: string | null;
  stop_price: string | null;
  created_at_ns: number;
  updated_at_ns: number;
  position_id: string | null;
}

export interface Fill {
  id: string;
  order_id: string;
  symbol: string;
  side: Side;
  price: string;
  quantity: string;
  fees: string;
  executed_at_ns: number;
  position_id: string | null;
}

export interface DepthLevel {
  price: string;
  quantity: string;
  orders: number;
}

export interface Book {
  symbol: string;
  bids: DepthLevel[];
  asks: DepthLevel[];
  quote_bid: string | null;
  quote_ask: string | null;
  quote_bid_size: string | null;
  quote_ask_size: string | null;
  quote_ts_ns: number | null;
  last_trade: string | null;
  reference: string | null;
}

export interface Risk {
  account_id: string;
  mode: string;
  state: "HEALTHY" | "AT_RISK" | "MARGIN_CALL" | "LIQUIDATING";
  equity: string;
  maintenance_requirement: string;
  pending_margin: string;
  pending_cash: string;
  excess: string;
  deficiency: string;
  margin_ratio_bps: number | null;
  cash_buying_power: string;
  overnight_buying_power: string;
  day_trade_buying_power: string;
  day_trades_used: number;
  regime: string;
  stale_marks: boolean;
}

export interface Metrics {
  account_id: string;
  periods: number;
  is_significant: boolean;
  total_return: number;
  annualized_return: number;
  volatility: number;
  sharpe: number;
  sortino: number;
  calmar: number;
  max_drawdown: number;
  max_drawdown_amount: string;
  win_rate: number;
  best_period: number;
  worst_period: number;
  starting_equity: string;
  ending_equity: string;
}

export interface Health {
  status: string;
  database?: { dialect: string };
  events_processed: number;
  journal_seq: number;
  working_orders: number;
  market_data: {
    feed: string;
    connected: boolean;
    frames: number;
    reconnects: number;
    decode_errors: number;
    tracked_symbols: number;
    stale_symbols: string[];
  };
}

/**
 * A journal event as it arrives on the socket.
 *
 * The payload is deliberately left loose. The stream carries every event type the
 * engine can emit, including ones this client has no opinion about, and narrowing it
 * to a union here would mean a new backend event type breaking the build of a client
 * that only wanted to ignore it.
 */
export interface StreamEvent {
  event_type: string;
  version: number;
  payload: Record<string, string | number | boolean | null>;
}

/** One row of the tape: a print, with where it came from. */
export interface TapePrint {
  id: string;
  ts_ns: number;
  price: string;
  quantity: string;
  side: Side | null;
  /** `book` is a cross between two users of this system; `market` is an outside print. */
  origin: "book" | "market";
}
