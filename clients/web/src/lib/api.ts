/**
 * The REST client.
 *
 * Same-origin and relative throughout: in production FastAPI serves this bundle
 * itself, and in development Vite proxies these paths to it. One origin means no CORS
 * configuration to get wrong and nothing to reconfigure between the two.
 *
 * Token handling is the only interesting part. An access token lasts thirty minutes
 * and a refresh token a fortnight, so a session that outlives the former has to renew
 * it. `request` does that once, transparently, on a 401 -- and **serialises** the
 * renewal through a single shared promise, because a dashboard fires half a dozen
 * requests at once and six of them discovering an expired token together would
 * otherwise start six refreshes, five of which race to store a token the sixth has
 * already replaced.
 */

import type {
  Account,
  Balances,
  Book,
  Fill,
  Health,
  Instrument,
  Metrics,
  Order,
  OrderType,
  Position,
  Risk,
  Side,
  TimeInForce,
  Tokens,
  User,
} from "./types";

export interface AdminAccount {
  id: string;
  name: string;
  base_currency: string;
  mode: string;
}
export interface AdminUser {
  id: string;
  email: string;
  is_admin: boolean;
  is_active: boolean;
  created_at_ns: number;
  accounts: AdminAccount[];
}
export interface AdminFinancialRequest {
  request_id: string;
  account_id: string;
  requester_user_id: string;
  amount: string;
  reason: string;
  status: string;
  decision_reason: string | null;
  decision_by: string | null;
  created_at_ns: number;
  updated_at_ns: number;
}

const STORAGE_KEY = "tengine.session";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

interface Session {
  access: string;
  refresh: string;
}

let session: Session | null = load();
let refreshing: Promise<boolean> | null = null;

function load(): Session | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? (JSON.parse(raw) as Session) : null;
  } catch {
    // A private window, or storage the browser refuses. Sign-in still works; it just
    // will not survive a reload, which is a degraded experience rather than a broken one.
    return null;
  }
}

function save(next: Session | null): void {
  session = next;
  try {
    if (next) localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    else localStorage.removeItem(STORAGE_KEY);
  } catch {
    /* see load() */
  }
}

export function currentToken(): string | null {
  return session?.access ?? null;
}

export function isSignedIn(): boolean {
  return session !== null;
}

export function signOut(): void {
  save(null);
}

async function detail(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail)) {
      // FastAPI's validation errors: an array of {loc, msg}. The message alone is what
      // a trader can act on; the location is for a developer reading the console.
      const first = body.detail[0] as { msg?: string } | undefined;
      if (first?.msg) return first.msg;
    }
    return response.statusText;
  } catch {
    return response.statusText || `HTTP ${response.status}`;
  }
}

async function renew(): Promise<boolean> {
  if (!session) return false;
  refreshing ??= (async () => {
    try {
      const response = await fetch("/auth/refresh", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ refresh_token: session?.refresh }),
      });
      if (!response.ok) {
        save(null);
        return false;
      }
      const tokens = (await response.json()) as Tokens;
      save({ access: tokens.access_token, refresh: tokens.refresh_token });
      return true;
    } finally {
      refreshing = null;
    }
  })();
  return refreshing;
}

async function request<T>(path: string, init: RequestInit = {}, retry = true): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body) headers.set("content-type", "application/json");
  if (session) headers.set("authorization", `Bearer ${session.access}`);

  const response = await fetch(path, { ...init, headers });

  if (response.status === 401 && retry && session) {
    if (await renew()) return request<T>(path, init, false);
  }
  if (!response.ok) throw new ApiError(response.status, await detail(response));
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

const get = <T>(path: string) => request<T>(path);
const post = <T>(path: string, body: unknown) =>
  request<T>(path, { method: "POST", body: JSON.stringify(body) });

export const api = {
  // ---- auth ---------------------------------------------------------------

  async register(email: string, password: string, mode: "CASH" | "MARGIN"): Promise<void> {
    const tokens = await post<Tokens>("/auth/register", { email, password, mode });
    save({ access: tokens.access_token, refresh: tokens.refresh_token });
  },

  async login(email: string, password: string): Promise<void> {
    const tokens = await post<Tokens>("/auth/login", { email, password });
    save({ access: tokens.access_token, refresh: tokens.refresh_token });
  },

  me: () => get<User>("/auth/me"),

  // ---- reference ----------------------------------------------------------

  accounts: () => get<Account[]>("/accounts"),
  instruments: () => get<Instrument[]>("/instruments"),
  health: () => get<Health>("/health"),

  // ---- portfolio ----------------------------------------------------------

  balances: (accountId: string) => get<Balances>(`/accounts/${accountId}/balances`),
  positions: () => get<Position[]>("/positions"),
  orders: () => get<Order[]>("/orders"),
  fills: () => get<Fill[]>("/orders/fills"),
  risk: (accountId: string) => get<Risk>(`/accounts/${accountId}/risk`),
  metrics: (accountId: string) => get<Metrics>(`/accounts/${accountId}/metrics`),

  // ---- market -------------------------------------------------------------

  book: (symbol: string) => get<Book>(`/market/book/${encodeURIComponent(symbol)}`),

  pushQuote: (symbol: string, bid: string, ask: string, bidSize: string, askSize: string) =>
    post<{ symbol: string }>("/market/quote", {
      symbol,
      bid,
      ask,
      bid_size: bidSize,
      ask_size: askSize,
    }),

  // ---- administrator ------------------------------------------------------

  adminUsers: () => get<AdminUser[]>("/admin/users"),
  adminDeposits: () => get<AdminFinancialRequest[]>("/admin/deposits?limit=200"),
  adminWithdrawals: () => get<AdminFinancialRequest[]>("/admin/withdrawals?limit=200"),
  adminSetUserStatus: (userId: string, isActive: boolean, reason: string) =>
    request("/admin/users/" + encodeURIComponent(userId) + "/status", {
      method: "PATCH",
      body: JSON.stringify({ is_active: isActive, reason }),
    }),
  adminAdjust: (accountId: string, amount: string, direction: "CREDIT" | "DEBIT", reason: string) =>
    request("/admin/accounts/" + encodeURIComponent(accountId) + "/adjustments", {
      method: "POST",
      headers: { "Idempotency-Key": crypto.randomUUID() },
      body: JSON.stringify({ amount, direction, reason }),
    }),
  adminApproveDeposit: (id: string, reason: string) =>
    post("/admin/deposits/" + encodeURIComponent(id) + "/approve", { reason }),
  adminRejectDeposit: (id: string, reason: string) =>
    post("/admin/deposits/" + encodeURIComponent(id) + "/reject", { reason }),
  adminApproveWithdrawal: (id: string, reason: string) =>
    post("/admin/withdrawals/" + encodeURIComponent(id) + "/approve", { reason }),
  adminRejectWithdrawal: (id: string, reason: string) =>
    post("/admin/withdrawals/" + encodeURIComponent(id) + "/reject", { reason }),
  adminAdjustments: (accountId: string) =>
    get<Array<{ adjustment_id: string; account_id: string; direction: string; amount: string; reason: string; created_at_ns: number }>>(
      "/admin/accounts/" + encodeURIComponent(accountId) + "/adjustments",
    ),

  // ---- trading ------------------------------------------------------------

  place: (order: {
    account_id: string;
    symbol: string;
    side: Side;
    order_type: OrderType;
    quantity: string;
    time_in_force: TimeInForce;
    limit_price?: string;
    stop_price?: string;
  }) => post<Order>("/orders", order),

  cancel: (orderId: string) =>
    request<Order>(`/orders/${encodeURIComponent(orderId)}`, { method: "DELETE" }),
};
