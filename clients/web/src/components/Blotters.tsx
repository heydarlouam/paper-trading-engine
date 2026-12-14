/**
 * Positions, orders and fills.
 *
 * All three are server-owned projections; this file renders them and nothing more.
 * Every figure a trader might act on — realised PnL, average cost, filled quantity —
 * is computed once, in the ledger, and read here. Recomputing any of it in the browser
 * would be a second implementation of the accounting, and eventually a second answer.
 */

import { Fragment, useRef, useState } from "react";
import { api, ApiError } from "../lib/api";
import type { Order, TimeInForce } from "../lib/types";
import { buildTradeCycles } from "../lib/trades";
import { useStore } from "../store";
import {
  clockTime,
  directionClass,
  money,
  price as fmtPrice,
  quantity as fmtQuantity,
  signedMoney,
} from "../lib/format";
import { Badge, Button, Empty, Panel } from "./ui";

type Tab = "positions" | "orders" | "fills" | "tradeHistory";

const TERMINAL = new Set(["FILLED", "CANCELED", "REJECTED", "EXPIRED"]);

const STATUS_TONE: Record<string, string> = {
  FILLED: "good",
  PARTIALLY_FILLED: "accent",
  PENDING: "neutral",
  NEW: "neutral",
  CANCELED: "neutral",
  REJECTED: "critical",
  EXPIRED: "warning",
};

function Th({ children, right = false }: { children?: React.ReactNode; right?: boolean }) {
  return (
    <th
      className={`px-3 py-1.5 text-[10px] font-medium tracking-[0.06em] text-ink-3 uppercase ${right ? "text-right" : "text-left"}`}
    >
      {children}
    </th>
  );
}

function Td({
  children,
  right = false,
  className = "",
}: {
  children: React.ReactNode;
  right?: boolean;
  className?: string;
}) {
  return (
    <td className={`px-3 py-1.5 text-[12px] ${right ? "text-right" : ""} ${className}`}>
      {children}
    </td>
  );
}

function Positions() {
  const positions = useStore((state) => state.positions);
  const orders = useStore((state) => state.orders);
  const accountId = useStore((state) => state.accountId);
  const refresh = useStore((state) => state.refreshPortfolio);
  const raise = useStore((state) => state.raise);
  const [closing, setClosing] = useState<string | null>(null);
  const [savingProtection, setSavingProtection] = useState(false);
  const [editQuantity, setEditQuantity] = useState("");
  const editCloseRequest = useRef<{ quantity: string; key: string } | null>(null);
  const [closeTarget, setCloseTarget] = useState<(typeof positions)[number] | null>(null);
  const [closeQuantity, setCloseQuantity] = useState("");
  const [protectionTarget, setProtectionTarget] = useState<(typeof positions)[number] | null>(null);
  const [stopLoss, setStopLoss] = useState("");
  const [takeProfit, setTakeProfit] = useState("");

  function protectionFor(positionId: string) {
    const active = orders.filter((order) => order.position_id === positionId && !TERMINAL.has(order.status));
    return {
      stop: active.find((order) => order.order_type === "STOP")?.stop_price ?? "",
      take: active.find((order) => order.order_type === "LIMIT")?.limit_price ?? "",
    };
  }

  async function close(positionId: string, symbol: string, quantity?: string) {
    if (!accountId || closing) return;
    const label = quantity ? `${quantity} lots of ${symbol}` : `the entire ${symbol} position`;
    if (!window.confirm(`Close ${label} at market? The engine applies the executable bid/ask and closing fee.`)) return;
    setClosing(positionId);
    try {
      await api.closePosition(positionId, accountId, quantity);
      setCloseTarget(null);
      setCloseQuantity("");
      await refresh();
    } catch (error) {
      raise(error instanceof ApiError ? error.message : String(error));
    } finally {
      setClosing(null);
    }
  }

  function beginProtection(position: (typeof positions)[number]) {
    const current = protectionFor(position.position_id);
    setProtectionTarget(position);
    setEditQuantity(String(Math.abs(Number(position.quantity))));
    setStopLoss(current.stop);
    setTakeProfit(current.take);
    editCloseRequest.current = null;
  }

  async function saveProtection(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!protectionTarget || !accountId || savingProtection) return;
    const openQuantity = Math.abs(Number(protectionTarget.quantity));
    const requestedQuantity = Number(editQuantity.trim());
    if (!/^\d+(\.\d+)?$/.test(editQuantity.trim()) ||
        !Number.isFinite(requestedQuantity) || requestedQuantity <= 0 ||
        requestedQuantity > openQuantity) {
      raise(`New volume must be positive and no greater than the current ${fmtQuantity(String(openQuantity))} lots. Increase volume by opening another position.`);
      return;
    }
    setSavingProtection(true);
    try {
      await api.setPositionProtection(protectionTarget.position_id, {
        stop_loss: stopLoss.trim() || null,
        take_profit: takeProfit.trim() || null,
      });
      if (requestedQuantity < openQuantity) {
        const closeQuantity = (openQuantity - requestedQuantity).toFixed(8).replace(/\.?0+$/, "");
        if (editCloseRequest.current?.quantity !== closeQuantity) {
          editCloseRequest.current = { quantity: closeQuantity, key: crypto.randomUUID() };
        }
        await api.closePosition(
          protectionTarget.position_id,
          accountId,
          closeQuantity,
          editCloseRequest.current.key,
        );
      }
      setProtectionTarget(null);
      editCloseRequest.current = null;
      await refresh();
    } catch (error) {
      raise(error instanceof ApiError ? error.message : String(error));
    } finally {
      setSavingProtection(false);
    }
  }

  if (positions.length === 0) return <Empty>No open positions.</Empty>;

  return (
    <>
      <table className="w-full">
        <thead className="sticky top-0 bg-surface">
          <tr>
            <Th>Symbol</Th>
            <Th right>Quantity</Th>
            <Th right>Avg cost</Th>
            <Th right>Mark</Th>
            <Th right>Unrealised</Th>
            <Th right>Realised</Th>
            <Th>SL / TP</Th>
            <Th right>Action</Th>
          </tr>
        </thead>
        <tbody>
          {positions.map((position) => {
            const protection = protectionFor(position.position_id);
            return (
              <tr key={position.position_id} className="border-t border-hairline/60 hover:bg-white/[0.03]">
                <Td className="font-medium">{position.symbol}</Td>
                <Td right className={`tnum ${directionClass(position.quantity)}`}>
                  {Number(position.quantity) > 0 ? "+" : ""}
                  {fmtQuantity(position.quantity)}
                </Td>
                <Td right className="tnum text-ink-2">{fmtPrice(position.average_cost)}</Td>
                <Td right className="tnum text-ink-2">{position.mark ? fmtPrice(position.mark) : "—"}</Td>
                <Td right className={`tnum ${directionClass(position.unrealized_pnl)}`}>
                  {position.unrealized_pnl === null ? "—" : signedMoney(position.unrealized_pnl)}
                </Td>
                <Td right className={`tnum ${directionClass(position.realized_pnl)}`}>{signedMoney(position.realized_pnl)}</Td>
                <Td className="text-[10px] text-ink-3">
                  <div>SL: {protection.stop ? fmtPrice(protection.stop) : "—"}</div>
                  <div>TP: {protection.take ? fmtPrice(protection.take) : "—"}</div>
                </Td>
                <Td right>
                  <div className="flex justify-end gap-1">
                    <Button variant="ghost" disabled={!accountId || closing !== null} onClick={() => beginProtection(position)}>Edit</Button>
                    <Button variant="ghost" disabled={!accountId || closing !== null} onClick={() => { setCloseTarget(position); setCloseQuantity(""); }}>Partial</Button>
                    <Button variant="ghost" disabled={!accountId || closing !== null} onClick={() => void close(position.position_id, position.symbol)}>
                      {closing === position.position_id ? "Closing…" : "Close"}
                    </Button>
                  </div>
                </Td>
              </tr>
            );
          })}
        </tbody>
      </table>

      {closeTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
          <form
            className="w-full max-w-sm space-y-3 rounded-lg border border-hairline bg-surface p-4 shadow-xl"
            onSubmit={(event) => {
              event.preventDefault();
              const open = Math.abs(Number(closeTarget.quantity));
              const requested = Number(closeQuantity);
              if (!/^\d+(\.\d+)?$/.test(closeQuantity.trim()) || !Number.isFinite(requested) || requested <= 0 || requested > open) {
                raise(`Enter a positive close quantity no greater than ${fmtQuantity(String(open))} lots.`);
                return;
              }
              void close(closeTarget.position_id, closeTarget.symbol, closeQuantity.trim());
            }}
          >
            <h3 className="text-sm font-semibold">Partial close · {closeTarget.symbol}</h3>
            <p className="text-[11px] text-ink-3">Open quantity: {fmtQuantity(String(Math.abs(Number(closeTarget.quantity))))} lots. Enter the amount to close; the remaining position stays open.</p>
            <label className="block text-xs text-ink-3">Quantity to close
              <input autoFocus className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" inputMode="decimal" value={closeQuantity} onChange={(event) => setCloseQuantity(event.target.value)} placeholder="0.01" required />
            </label>
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setCloseTarget(null)}>Cancel</Button>
              <Button variant="primary" type="submit" disabled={closing !== null || !closeQuantity.trim()}>Close quantity</Button>
            </div>
          </form>
        </div>
      )}

      {protectionTarget && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
          <form className="w-full max-w-sm space-y-3 rounded-lg border border-hairline bg-surface p-4 shadow-xl" onSubmit={(event) => void saveProtection(event)}>
            <h3 className="text-sm font-semibold">Edit position · {protectionTarget.symbol}</h3>
            <p className="text-[11px] text-ink-3">Adjust the remaining volume and protection for this exact position. Volume can be reduced here; to increase exposure, place another order.</p>
            <label className="block text-xs text-ink-3">Open volume (lots)
              <input autoFocus className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" inputMode="decimal" value={editQuantity} onChange={(event) => setEditQuantity(event.target.value)} required />
            </label>
            <label className="block text-xs text-ink-3">Stop loss
              <input className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" inputMode="decimal" value={stopLoss} onChange={(event) => setStopLoss(event.target.value)} placeholder="Disabled" />
            </label>
            <label className="block text-xs text-ink-3">Take profit
              <input className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" inputMode="decimal" value={takeProfit} onChange={(event) => setTakeProfit(event.target.value)} placeholder="Disabled" />
            </label>
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setProtectionTarget(null)}>Cancel</Button>
              <Button variant="primary" type="submit" disabled={savingProtection}>{savingProtection ? "Saving…" : "Save changes"}</Button>
            </div>
          </form>
        </div>
      )}
    </>
  );
}

function Orders() {
  const orders = useStore((state) => state.orders);
  const refresh = useStore((state) => state.refreshPortfolio);
  const raise = useStore((state) => state.raise);
  const [cancelling, setCancelling] = useState<string | null>(null);
  const [editing, setEditing] = useState<Order | null>(null);
  const [editQuantity, setEditQuantity] = useState("");
  const [editLimit, setEditLimit] = useState("");
  const [editStop, setEditStop] = useState("");
  const [editTif, setEditTif] = useState<TimeInForce>("GTC");
  const [saving, setSaving] = useState(false);

  if (orders.length === 0) return <Empty>No orders yet.</Empty>;

  async function cancel(orderId: string) {
    setCancelling(orderId);
    try {
      await api.cancel(orderId);
      await refresh();
    } catch (error) {
      raise(error instanceof ApiError ? error.message : String(error));
    } finally {
      setCancelling(null);
    }
  }

  function beginEdit(order: Order) {
    setEditing(order);
    setEditQuantity(order.quantity);
    setEditLimit(order.limit_price ?? "");
    setEditStop(order.stop_price ?? "");
    setEditTif(order.time_in_force);
  }

  async function saveAmendment() {
    if (!editing || saving) return;
    setSaving(true);
    try {
      await api.amendOrder(editing.id, {
        quantity: editQuantity.trim(),
        limit_price: editing.order_type === "LIMIT" || editing.order_type === "STOP_LIMIT" ? editLimit.trim() : null,
        stop_price: editing.order_type === "STOP" || editing.order_type === "STOP_LIMIT" ? editStop.trim() : null,
        time_in_force: editTif,
      });
      setEditing(null);
      await refresh();
    } catch (error) {
      raise(error instanceof ApiError ? error.message : String(error));
    } finally {
      setSaving(false);
    }
  }

  const sorted = [...orders].sort((a, b) => b.created_at_ns - a.created_at_ns);

  return (
    <>
    <table className="w-full">
      <thead className="sticky top-0 bg-surface">
        <tr>
          <Th>Time</Th>
          <Th>Symbol</Th>
          <Th>Side</Th>
          <Th>Type</Th>
          <Th right>Limit</Th>
          <Th right>Filled / total</Th>
          <Th right>Remaining</Th>
          <Th>Status</Th>
          <Th right />
        </tr>
      </thead>
      <tbody>
        {sorted.map((order) => (
          <tr key={order.id} className="border-t border-hairline/60 hover:bg-white/[0.03]">
            <Td className="tnum text-ink-3">{clockTime(order.created_at_ns)}</Td>
            <Td className="font-medium">{order.symbol}</Td>
            <Td>
              <span style={{ color: order.side === "BUY" ? "var(--dir-up)" : "var(--dir-down)" }}>
                {order.side === "BUY" ? "▲ Buy" : "▼ Sell"}
              </span>
            </Td>
            <Td className="text-ink-2">{order.order_type.replace("_", "-")}</Td>
            <Td right className="tnum text-ink-2">
              {order.limit_price ? fmtPrice(order.limit_price) : "—"}
            </Td>
            <Td right className="tnum text-ink-2">
              {fmtQuantity(order.filled_quantity)} / {fmtQuantity(order.quantity)}
            </Td>
            <Td right className="tnum text-ink-2">{fmtQuantity(order.leaves_quantity)}</Td>
            <Td>
              <Badge tone={STATUS_TONE[order.status] ?? "neutral"}>
                {order.status.replace("_", " ")}
              </Badge>
            </Td>
            <Td right>
              {!TERMINAL.has(order.status) && (
                <div className="flex justify-end gap-1">
                  <Button variant="ghost" onClick={() => beginEdit(order)}>Edit</Button>
                  <Button
                    variant="ghost"
                    disabled={cancelling === order.id}
                    onClick={() => void cancel(order.id)}
                  >
                    {cancelling === order.id ? "…" : "Cancel"}
                  </Button>
                </div>
              )}
            </Td>
          </tr>
        ))}
      </tbody>
    </table>
    {editing && (
      <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
        <form
          className="w-full max-w-md space-y-3 rounded-lg border border-hairline bg-surface p-4 shadow-xl"
          onSubmit={(event) => { event.preventDefault(); void saveAmendment(); }}
        >
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-semibold">Edit {editing.symbol} {editing.order_type.replace("_", "-")} order</h3>
            <button type="button" className="text-ink-3" onClick={() => setEditing(null)}>✕</button>
          </div>
          <p className="text-[11px] text-ink-3">Filled {fmtQuantity(editing.filled_quantity)} · Current total {fmtQuantity(editing.quantity)} · Remaining {fmtQuantity(editing.leaves_quantity)}. Order ID and filled history remain unchanged.</p>
          <label className="block text-xs text-ink-3">Total quantity (must be at least filled quantity; setting it equal cancels the remainder)
            <input className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" value={editQuantity} onChange={(e) => setEditQuantity(e.target.value)} required />
          </label>
          {(editing.order_type === "LIMIT" || editing.order_type === "STOP_LIMIT") && (
            <label className="block text-xs text-ink-3">Limit price
              <input className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" value={editLimit} onChange={(e) => setEditLimit(e.target.value)} required />
            </label>
          )}
          {(editing.order_type === "STOP" || editing.order_type === "STOP_LIMIT") && (
            <label className="block text-xs text-ink-3">Stop price
              <input className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" value={editStop} onChange={(e) => setEditStop(e.target.value)} required />
            </label>
          )}
          <label className="block text-xs text-ink-3">Time in force
            <select className="mt-1 w-full rounded border border-edge bg-plane p-2 text-sm text-ink" value={editTif} onChange={(e) => setEditTif(e.target.value as TimeInForce)}>
              {(["DAY", "GTC", "IOC", "FOK"] as TimeInForce[]).map((value) => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
          <div className="flex justify-end gap-2">
            <Button variant="ghost" onClick={() => setEditing(null)}>Discard</Button>
            <Button variant="primary" type="submit" disabled={saving || !/^\d+(\.\d+)?$/.test(editQuantity.trim())}>
              {saving ? "Saving…" : "Save changes"}
            </Button>
          </div>
        </form>
      </div>
    )}
    </>
  );
}

function Fills() {
  const fills = useStore((state) => state.fills);
  if (fills.length === 0) return <Empty>No executions yet.</Empty>;

  const sorted = [...fills].sort((a, b) => b.executed_at_ns - a.executed_at_ns);

  return (
    <table className="w-full">
      <thead className="sticky top-0 bg-surface">
        <tr>
          <Th>Time</Th>
          <Th>Symbol</Th>
          <Th>Side</Th>
          <Th right>Price</Th>
          <Th right>Quantity</Th>
          <Th right>Fees</Th>
          <Th right>Notional</Th>
        </tr>
      </thead>
      <tbody>
        {sorted.map((fill) => (
          <tr key={fill.id} className="row-in border-t border-hairline/60 hover:bg-white/[0.03]">
            <Td className="tnum text-ink-3">{clockTime(fill.executed_at_ns)}</Td>
            <Td className="font-medium">{fill.symbol}</Td>
            <Td>
              <span style={{ color: fill.side === "BUY" ? "var(--dir-up)" : "var(--dir-down)" }}>
                {fill.side === "BUY" ? "▲ Buy" : "▼ Sell"}
              </span>
            </Td>
            <Td right className="tnum">
              {fmtPrice(fill.price)}
            </Td>
            <Td right className="tnum text-ink-2">
              {fmtQuantity(fill.quantity)}
            </Td>
            <Td right className="tnum text-ink-3">
              {money(fill.fees)}
            </Td>
            <Td right className="tnum text-ink-2">
              {money(String(Number(fill.price) * Number(fill.quantity)))}
            </Td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function TradeHistory() {
  const fills = useStore((state) => state.fills);
  const tradeResults = useStore((state) => state.tradeResults);
  const cycles = buildTradeCycles(fills);
  const resultByPosition = new Map(tradeResults.map((result) => [result.position_id, result]));
  const [expanded, setExpanded] = useState<string | null>(null);

  if (cycles.length === 0) {
    return <Empty>No completed trades yet. A trade appears here after its position is fully closed.</Empty>;
  }

  return (
    <table className="w-full">
      <thead className="sticky top-0 bg-surface">
        <tr>
          <Th>Opened</Th><Th>Symbol</Th><Th>Direction</Th><Th right>Entry</Th>
          <Th right>Exit</Th><Th>Closed</Th><Th right>Size</Th><Th right>Net P&amp;L</Th><Th right>Details</Th>
        </tr>
      </thead>
      <tbody>
        {cycles.map((trade) => {
          const result = resultByPosition.get(trade.positionId ?? "");
          return (
            <Fragment key={trade.id}>
              <tr className="border-t border-hairline/60 hover:bg-white/[0.03]">
                <Td className="tnum text-ink-3">{clockTime(trade.openedAtNs)}</Td>
                <Td className="font-medium">{trade.symbol}</Td>
                <Td><span style={{ color: trade.side === "BUY" ? "var(--dir-up)" : "var(--dir-down)" }}>
                  {trade.side === "BUY" ? "▲ Long" : "▼ Short"}
                </span></Td>
                <Td right className="tnum">{fmtPrice(trade.entryPrice)}</Td>
                <Td right className="tnum">{fmtPrice(trade.exitPrice)}</Td>
                <Td className="tnum text-ink-3">{clockTime(trade.closedAtNs)}</Td>
                <Td right className="tnum">{fmtQuantity(trade.entryQuantity)}</Td>
                <Td right className={`tnum ${result ? directionClass(result.net_pnl) : "text-ink-3"}`}>
                  {result ? signedMoney(result.net_pnl) : "—"}
                </Td>
                <Td right><Button variant="ghost" onClick={() => setExpanded(expanded === trade.id ? null : trade.id)}>
                  {expanded === trade.id ? "Hide" : "View"}
                </Button></Td>
              </tr>
              {expanded === trade.id && (
                <tr className="border-t border-hairline/40 bg-plane/40">
                  <td colSpan={9} className="p-3">
                    <div className="mb-2 flex flex-wrap gap-x-5 gap-y-1 text-[10px] font-medium uppercase tracking-wide text-ink-3">
                      <span>One position lifecycle · {trade.positionId}</span>
                      {result && <span>Gross P&amp;L: {signedMoney(result.realized_pnl)}</span>}
                      {result && <span>Fees: {money(result.fees)}</span>}
                      {result && <span>Net P&amp;L: {signedMoney(result.net_pnl)}</span>}
                    </div>
                    <table className="w-full">
                      <thead><tr><Th>Execution time</Th><Th>Role</Th><Th>Action</Th><Th right>Price</Th><Th right>Quantity</Th><Th right>Fee</Th></tr></thead>
                      <tbody>
                        {trade.fills.map((fill) => {
                          const isEntry = fill.side === trade.side;
                          return (
                            <tr key={fill.id} className="border-t border-hairline/40">
                              <Td className="tnum text-ink-3">{clockTime(fill.executed_at_ns)}</Td>
                              <Td className="text-ink-2">{isEntry ? "Entry execution" : "Exit execution"}</Td>
                              <Td><span style={{ color: fill.side === "BUY" ? "var(--dir-up)" : "var(--dir-down)" }}>
                                {fill.side === "BUY" ? "▲ Buy" : "▼ Sell"}
                              </span></Td>
                              <Td right className="tnum">{fmtPrice(fill.price)}</Td>
                              <Td right className="tnum">{fmtQuantity(fill.quantity)}</Td>
                              <Td right className="tnum text-ink-3">{money(fill.fees)}</Td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </td>
                </tr>
              )}
            </Fragment>
          );
        })}
      </tbody>
    </table>
  );
}

export function Blotters() {
  const [tab, setTab] = useState<Tab>("positions");
  // Each of these selects a primitive. A selector that builds an object would return a
  // fresh reference on every call, and zustand's store subscription compares snapshots
  // by identity -- so the component would re-render forever.
  const positionCount = useStore((state) => state.positions.length);
  const workingCount = useStore(
    (state) => state.orders.filter((order) => !TERMINAL.has(order.status)).length,
  );
  const fills = useStore((state) => state.fills);
  const fillCount = fills.length;
  const tradeCount = buildTradeCycles(fills).length;

  const tabs: { id: Tab; label: string; count: number }[] = [
    { id: "positions", label: "Positions", count: positionCount },
    { id: "orders", label: "Orders", count: workingCount },
    { id: "fills", label: "Fills", count: fillCount },
    { id: "tradeHistory", label: "Trade History", count: tradeCount },
  ];

  return (
    <Panel
      title={tabs.find((entry) => entry.id === tab)?.label ?? "Blotter"}
      className="h-full min-h-0"
      actions={
        <div className="flex gap-1">
          {tabs.map((entry) => (
            <button
              key={entry.id}
              type="button"
              onClick={() => setTab(entry.id)}
              className={`rounded px-2 py-0.5 text-[11px] transition-colors ${
                tab === entry.id
                  ? "bg-raised text-ink"
                  : "text-ink-3 hover:bg-raised/60 hover:text-ink-2"
              }`}
            >
              {entry.label}
              {entry.count > 0 && <span className="tnum ml-1 text-ink-3">{entry.count}</span>}
            </button>
          ))}
        </div>
      }
    >
      {tab === "positions" && <Positions />}
      {tab === "orders" && <Orders />}
      {tab === "fills" && <Fills />}
      {tab === "tradeHistory" && <TradeHistory />}
    </Panel>
  );
}
