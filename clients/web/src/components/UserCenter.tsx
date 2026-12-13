import { useEffect, useRef, useState } from "react";
import { api, ApiError, type AdminFinancialRequest, type LedgerEntry } from "../lib/api";
import { useStore } from "../store";
import type { Account, Balances, Metrics, Risk, User } from "../lib/types";
import { marginRatio, money } from "../lib/format";
import { performanceFigures } from "../lib/performance";
import { DEMO_INTRADAY_LABEL, DEMO_INTRADAY_NOTE, regimeLabel } from "../lib/risk";
import { Badge, Button, Empty, Field, Panel, inputClass } from "./ui";

type Tab = "profile" | "deposit" | "withdrawal" | "activity" | "risk";

export function UserCenter({ onBack }: { onBack: () => void }) {
  const financialRevision = useStore((state) => state.financialRevision);
  const accountLoadVersion = useRef(0);
  const [tab, setTab] = useState<Tab>("profile");
  const [user, setUser] = useState<User | null>(null);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [accountId, setAccountId] = useState("");
  const [deposits, setDeposits] = useState<AdminFinancialRequest[]>([]);
  const [withdrawals, setWithdrawals] = useState<AdminFinancialRequest[]>([]);
  const [ledger, setLedger] = useState<LedgerEntry[]>([]);
  const [balances, setBalances] = useState<Balances | null>(null);
  const [risk, setRisk] = useState<Risk | null>(null);
  const [metrics, setMetrics] = useState<Metrics | null>(null);
  const figures = metrics ? performanceFigures(metrics) : null;
  const [amount, setAmount] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  async function loadAccount(selected: string) {
    const version = ++accountLoadVersion.current;
    setAccountId(selected);
    if (!selected) {
      setDeposits([]);
      setWithdrawals([]);
      setLedger([]);
      setBalances(null);
      setRisk(null);
      setMetrics(null);
      return;
    }
    const [d, w, l, b] = await Promise.all([
      api.myDeposits(selected), api.myWithdrawals(selected), api.ledger(selected, 200),
      api.balances(selected),
    ]);
    if (version !== accountLoadVersion.current) return;
    setDeposits(d);
    setWithdrawals(w);
    setLedger(l);
    setBalances(b);
    const [r, m] = await Promise.all([
      api.risk(selected).catch(() => null),
      api.metrics(selected).catch(() => null),
    ]);
    if (version !== accountLoadVersion.current) return;
    setRisk(r);
    setMetrics(m);
  }

  async function load() {
    const [me, owned] = await Promise.all([api.me(), api.accounts()]);
    setUser(me);
    setAccounts(owned);
    const selected = accountId && owned.some((a) => a.id === accountId) ? accountId : owned[0]?.id ?? "";
    await loadAccount(selected);
  }

  useEffect(() => { void load().catch((e) => setError(e instanceof Error ? e.message : String(e))); }, []);

  // Refresh ledger and request statuses when the shared WebSocket reports a financial event.
  // Market quotes and order-book events do not increment this counter, so they cannot spam this view.
  useEffect(() => {
    if (!accountId) return;
    void loadAccount(accountId).catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, [financialRevision]);

  async function submit(kind: "deposit" | "withdrawal") {
    if (!accountId || busy) return;
    setBusy(true); setError(null); setNotice(null);
    try {
      const input = { amount: amount.trim(), reason: reason.trim() };
      if (kind === "deposit") await api.requestDeposit(accountId, input);
      else await api.requestWithdrawal(accountId, input);
      setAmount(""); setReason("");
      setNotice("Demo funding request submitted. It will not change your balance until the administrator approves it.");
      await load();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : String(e));
    } finally { setBusy(false); }
  }

  const requests = tab === "deposit" ? deposits : withdrawals;
  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex items-center justify-between border-b border-hairline bg-surface px-4 py-3">
        <div><div className="text-sm font-semibold">User center</div><div className="text-[11px] text-ink-3">Demo account · Virtual funds only</div></div>
        <div className="flex items-center gap-2">
          <select className={inputClass} value={accountId} onChange={(e) => void loadAccount(e.target.value).catch((error) => setError(error instanceof Error ? error.message : String(error)))}>
            {accounts.map((a) => <option key={a.id} value={a.id}>{a.name} · {a.base_currency}</option>)}
          </select>
          <Button variant="ghost" onClick={onBack}>Back to trading</Button>
        </div>
      </header>
      <nav className="flex flex-wrap gap-1 border-b border-hairline px-3 py-2">
        {(["profile","deposit","withdrawal","activity","risk"] as Tab[]).map((item) =>
          <Button key={item} variant={tab === item ? "primary" : "ghost"} onClick={() => setTab(item)}>
            {{profile:"Profile",deposit:"Demo deposit",withdrawal:"Demo withdrawal",activity:"Financial activity",risk:"Risk & performance"}[item]}
          </Button>
        )}
      </nav>
      <main className="min-h-0 flex-1 overflow-auto p-4">
        {error && <p role="alert" className="mb-3 rounded border border-critical/40 p-2 text-critical">{error}</p>}
        {notice && <p role="status" className="mb-3 rounded border border-good/40 p-2 text-good">{notice}</p>}
        {tab === "profile" && <div className="grid gap-3 md:grid-cols-2">
          <Panel title="User profile" bodyClassName="space-y-3 p-4">
            <Info label="Email" value={user?.email ?? "Loading…"} />
            <Info label="User ID" value={user?.id ?? "—"} />
            <Info label="Role" value={user?.is_admin ? "Administrator" : "Trader"} />
            <Info label="Account status" value={user?.is_active ? "Active" : "Disabled"} />
            <Info label="Registered" value={user ? new Date(user.created_at_ns / 1e6).toLocaleString() : "—"} />
            <p className="text-[11px] text-ink-3">The current user record does not store a name, phone number, postal address or date of birth. These fields are intentionally not fabricated.</p>
          </Panel>
          <Panel title="Trading account" bodyClassName="space-y-3 p-4">
            {accounts.map((a) => <div key={a.id} className="rounded border border-hairline p-3">
              <div className="font-medium">{a.name}</div>
              <Info label="Account ID" value={a.id} />
              <Info label="Base currency" value={a.base_currency} />
              <Info label="Mode" value={a.mode} />
              {balances && a.id === accountId && <>
                <Info label="Cash balance" value={money(balances.cash)} />
                <Info label="Equity" value={money(balances.equity)} />
                <Info label="Unrealised PnL" value={money(balances.unrealized_pnl)} />
              </>}
            </div>)}
          </Panel>
        </div>}
        {(tab === "deposit" || tab === "withdrawal") && <div className="grid max-w-3xl gap-3 md:grid-cols-2">
          <Panel title={tab === "deposit" ? "Request demo deposit" : "Request demo withdrawal"} bodyClassName="space-y-3 p-4">
            <label className="block text-[10px] text-ink-3">Account</label>
            <Field label="Amount (exact decimal)"><input className={inputClass} inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} placeholder="1000.00" /></Field>
            <Field label="Reason"><textarea className={inputClass} rows={3} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Reason for this demo request" /></Field>
            <Button variant="primary" disabled={busy || !accountId || !/^\d+(\.\d+)?$/.test(amount) || reason.trim().length < 3} onClick={() => void submit(tab as "deposit" | "withdrawal")}>
              {busy ? "Submitting…" : "Submit request"}
            </Button>
            <p className="text-[11px] text-ink-3">Simulation only. No bank, wallet, payment gateway or real-money transfer is involved.</p>
          </Panel>
          <Panel title="Request history" bodyClassName="p-3">
            {requests.length === 0 ? <Empty>No requests yet.</Empty> : <div className="space-y-2">
              {requests.map((r) => <div key={r.request_id} className="rounded border border-hairline p-3">
                <div className="flex items-center justify-between"><strong className="tnum">{money(r.amount)}</strong><Badge tone={r.status === "APPROVED" ? "good" : r.status === "REJECTED" ? "critical" : "warning"}>{r.status}</Badge></div>
                <p className="mt-1 text-[11px] text-ink-3">{r.reason}</p>
                {r.decision_reason && <p className="mt-1 text-[11px] text-ink-2">Decision: {r.decision_reason}</p>}
                <p className="mt-1 text-[10px] text-ink-3">{new Date(r.created_at_ns / 1e6).toLocaleString()}</p>
              </div>)}
            </div>}
          </Panel>
        </div>}
        {tab === "risk" && <div className="grid gap-3 md:grid-cols-2">
          <Panel title="Live account risk" bodyClassName="space-y-3 p-4">
            {risk ? <>
              <Info label="Risk state" value={risk.state} />
              <Info label="Regime" value={regimeLabel(risk.regime)} />
              <Info label="Equity" value={money(risk.equity)} />
              <Info label="Maintenance requirement" value={money(risk.maintenance_requirement)} />
              <Info label="Pending margin" value={money(risk.pending_margin)} />
              <Info label="Excess / deficiency" value={`${money(risk.excess)} / ${money(risk.deficiency)}`} />
              <Info label="Margin ratio" value={marginRatio(risk.margin_ratio_bps)} />
              <Info label="Cash buying power" value={money(risk.cash_buying_power)} />
              <Info label="Overnight buying power" value={money(risk.overnight_buying_power)} />
              <Info label={DEMO_INTRADAY_LABEL} value={money(risk.day_trade_buying_power)} />
              <p className="text-[11px] text-ink-3">{DEMO_INTRADAY_NOTE}</p>
              <Info label="Stale marks" value={risk.stale_marks ? "Yes — valuation may be stale" : "No"} />
            </> : <Empty>Risk data is not available.</Empty>}
          </Panel>
          <Panel title="Performance metrics" bodyClassName="space-y-3 p-4">
            {metrics ? <>
              <Info label="Observation periods" value={figures!.sample} />
              <Info label="Total return" value={figures!.totalReturn} />
              <Info label="Annualised return" value={figures!.annualisedReturn} />
              <Info label="Volatility" value={figures!.volatility} />
              <Info label="Sharpe" value={figures!.sharpe} />
              <Info label="Sortino" value={figures!.sortino} />
              <Info label="Maximum drawdown" value={`${figures!.maxDrawdown} · ${money(figures!.maxDrawdownAmount)}`} />
              <Info label="Win rate" value={figures!.winRate} />
              <Info label="Starting / ending equity" value={`${money(metrics.starting_equity)} / ${money(metrics.ending_equity)}`} />
            </> : <Empty>Performance metrics are not available.</Empty>}
            <p className="text-[11px] text-ink-3">Performance statistics are estimates derived from available history, not ledger balances or guaranteed future results.</p>
          </Panel>
        </div>}
        {tab === "activity" && <Panel title="Account ledger" bodyClassName="p-3">
          {ledger.length === 0 ? <Empty>No ledger activity.</Empty> : <div className="overflow-auto"><table className="w-full text-left text-xs">
            <thead><tr className="text-ink-3"><th className="p-2">Time</th><th className="p-2">Account</th><th className="p-2 text-right">Debit</th><th className="p-2 text-right">Credit</th></tr></thead>
            <tbody>{ledger.map((entry) => <tr key={entry.id} className="border-t border-hairline"><td className="p-2">{new Date(entry.created_at_ns / 1e6).toLocaleString()}</td><td className="p-2">{entry.account_type}</td><td className="p-2 text-right tnum">{money(entry.debit)}</td><td className="p-2 text-right tnum">{money(entry.credit)}</td></tr>)}</tbody>
          </table></div>}
        </Panel>}
      </main>
    </div>
  );
}

function Info({ label, value }: { label: string; value: string }) {
  return <div><div className="text-[10px] uppercase tracking-wider text-ink-3">{label}</div><div className="break-all text-sm text-ink-2">{value}</div></div>;
}
