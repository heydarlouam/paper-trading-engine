/**
 * The order ticket.
 *
 * Two rules shape it. First, **the server validates**: quantity, price and buying power
 * are all checked by the pre-trade risk gate, and duplicating those rules here would
 * create a second, subtly different opinion about what is allowed. The ticket does the
 * one check the server cannot — that the fields a chosen order type needs are present —
 * and otherwise sends the request and shows what comes back.
 *
 * Second, **money never becomes a number**. The strings typed here go to the API as
 * strings; nothing parses them into a float on the way. The backend keeps money as
 * fixed-point integers precisely so this boundary stays exact.
 */

import { useState } from "react";
import { api, ApiError } from "../lib/api";
import { useStore } from "../store";
import type { OrderType, Side, TimeInForce } from "../lib/types";
import { Button, Field, inputClass, Panel } from "./ui";

const TYPES: OrderType[] = ["MARKET", "LIMIT", "STOP", "STOP_LIMIT"];
const TIFS: TimeInForce[] = ["DAY", "GTC", "IOC", "FOK"];

const NEEDS_LIMIT = new Set<OrderType>(["LIMIT", "STOP_LIMIT"]);
const NEEDS_STOP = new Set<OrderType>(["STOP", "STOP_LIMIT"]);

export function OrderTicket({ limitPrice, onLimitPrice }: {
  limitPrice: string;
  onLimitPrice: (value: string) => void;
}) {
  const accountId = useStore((state) => state.accountId);
  const symbol = useStore((state) => state.symbol);
  const raise = useStore((state) => state.raise);
  const refresh = useStore((state) => state.refreshPortfolio);

  const [orderType, setOrderType] = useState<OrderType>("LIMIT");
  const [tif, setTif] = useState<TimeInForce>("GTC");
  const [quantity, setQuantity] = useState("10");
  const [stopPrice, setStopPrice] = useState("");
  const [pending, setPending] = useState<Side | null>(null);
  const [note, setNote] = useState<string | null>(null);

  async function submit(side: Side) {
    if (!accountId) return;
    if (NEEDS_LIMIT.has(orderType) && !limitPrice) {
      raise(`A ${orderType.replace("_", " ").toLowerCase()} order needs a limit price`);
      return;
    }
    if (NEEDS_STOP.has(orderType) && !stopPrice) {
      raise(`A ${orderType.replace("_", " ").toLowerCase()} order needs a stop price`);
      return;
    }

    setPending(side);
    setNote(null);
    try {
      const placed = await api.place({
        account_id: accountId,
        symbol,
        side,
        order_type: orderType,
        quantity,
        time_in_force: tif,
        ...(NEEDS_LIMIT.has(orderType) ? { limit_price: limitPrice } : {}),
        ...(NEEDS_STOP.has(orderType) ? { stop_price: stopPrice } : {}),
      });
      setNote(`${placed.side} ${placed.quantity} ${placed.symbol} — ${placed.status.toLowerCase()}`);
      await refresh();
    } catch (error) {
      // A refusal from the risk gate is the most interesting thing this panel can show,
      // so it is surfaced verbatim rather than flattened into "order failed".
      raise(error instanceof ApiError ? error.message : String(error));
    } finally {
      setPending(null);
    }
  }

  return (
    <Panel title="Ticket" hint={symbol} bodyClassName="p-3">
      <div className="grid grid-cols-2 gap-2">
        <Field label="Type">
          <select
            className={inputClass}
            value={orderType}
            onChange={(event) => setOrderType(event.target.value as OrderType)}
          >
            {TYPES.map((type) => (
              <option key={type} value={type}>
                {type.replace("_", "-")}
              </option>
            ))}
          </select>
        </Field>

        <Field label="Time in force">
          <select
            className={inputClass}
            value={tif}
            onChange={(event) => setTif(event.target.value as TimeInForce)}
          >
            {TIFS.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </Field>

        <Field label="Quantity">
          <input
            className={inputClass}
            inputMode="decimal"
            value={quantity}
            onChange={(event) => setQuantity(event.target.value)}
            placeholder="0"
          />
        </Field>

        <Field label="Limit">
          <input
            className={inputClass}
            inputMode="decimal"
            value={limitPrice}
            disabled={!NEEDS_LIMIT.has(orderType)}
            onChange={(event) => onLimitPrice(event.target.value)}
            placeholder={NEEDS_LIMIT.has(orderType) ? "0.00" : "n/a"}
          />
        </Field>

        {NEEDS_STOP.has(orderType) && (
          <div className="col-span-2">
            <Field label="Stop">
              <input
                className={inputClass}
                inputMode="decimal"
                value={stopPrice}
                onChange={(event) => setStopPrice(event.target.value)}
                placeholder="0.00"
              />
            </Field>
          </div>
        )}
      </div>

      <div className="mt-3 grid grid-cols-2 gap-2">
        <Button variant="buy" disabled={pending !== null || !accountId} onClick={() => submit("BUY")}>
          {pending === "BUY" ? "Sending…" : "Buy"}
        </Button>
        <Button
          variant="sell"
          disabled={pending !== null || !accountId}
          onClick={() => submit("SELL")}
        >
          {pending === "SELL" ? "Sending…" : "Sell"}
        </Button>
      </div>

      {note && <p className="mt-2 text-[11px] text-ink-3">{note}</p>}

      <p className="mt-3 border-t border-hairline pt-2 text-[11px] leading-relaxed text-ink-3">
        A limit order that crosses a resting one trades at{" "}
        <span className="text-ink-2">the resting order&rsquo;s price</span>, not yours. Click a
        level in the book to load its price here.
      </p>
    </Panel>
  );
}
