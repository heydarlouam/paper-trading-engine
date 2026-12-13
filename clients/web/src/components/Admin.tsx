import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError, type AdminFinancialRequest, type AdminUser } from "../lib/api";
import { useStore } from "../store";

type Tab = "overview" | "users" | "deposits" | "withdrawals";
const panel = "rounded-xl border border-hairline bg-surface p-4";
const field = "w-full rounded-md border border-hairline bg-plane px-3 py-2 text-[12px] text-ink outline-none focus:border-accent";
const button = "rounded-md border border-hairline px-3 py-2 text-[11px] font-medium text-ink-2 hover:border-accent hover:text-ink disabled:opacity-40";
const primary = "rounded-md bg-accent px-3 py-2 text-[11px] font-semibold text-white hover:bg-accent-dim disabled:opacity-40";

function message(error: unknown): string {
  return error instanceof ApiError ? error.message : error instanceof Error ? error.message : "Request failed";
}
function stamp(ns: number): string {
  return new Date(ns / 1_000_000).toLocaleString();
}

export function Admin({ onBack }: { onBack: () => void }) {
  const financialRevision = useStore((state) => state.financialRevision);
  const [tab, setTab] = useState<Tab>("overview");
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [deposits, setDeposits] = useState<AdminFinancialRequest[]>([]);
  const [withdrawals, setWithdrawals] = useState<AdminFinancialRequest[]>([]);
  const [health, setHealth] = useState<Record<string, unknown> | null>(null);
  const [selectedAccount, setSelectedAccount] = useState("");
  const [amount, setAmount] = useState("1000");
  const [direction, setDirection] = useState<"CREDIT" | "DEBIT">("CREDIT");
  const [reason, setReason] = useState("Administrator demo balance adjustment");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const accounts = useMemo(() => users.flatMap((u) => u.accounts.map((a) => ({ ...a, email: u.email }))), [users]);

  const load = useCallback(async () => {
    setError("");
    try {
      const me = await api.me();
      if (!me.is_admin) throw new Error("این حساب دسترسی مدیر ندارد.");
      const [u, d, w, h] = await Promise.all([
        api.adminUsers(), api.adminDeposits(), api.adminWithdrawals(), api.health(),
      ]);
      setUsers(u); setDeposits(d); setWithdrawals(w); setHealth(h as unknown as Record<string, unknown>);
      setSelectedAccount((current) => current || u.flatMap((x) => x.accounts)[0]?.id || "");
    } catch (e) { setError(message(e)); }
  }, []);

  useEffect(() => { void load(); }, [load]);

  // Keep financial queues and overview counts current when the shared stream reports money movement.
  useEffect(() => {
    if (financialRevision === 0) return;
    void load();
  }, [financialRevision, load]);

  async function run(action: () => Promise<unknown>, success: string) {
    setBusy(true); setError(""); setNotice("");
    try { await action(); setNotice(success); await load(); }
    catch (e) { setError(message(e)); }
    finally { setBusy(false); }
  }

  async function changeStatus(user: AdminUser) {
    const next = !user.is_active;
    const why = window.prompt(next ? "Reason for activating this user:" : "Reason for suspending this user:", "Administrator action");
    if (!why || why.trim().length < 3) return;
    await run(() => api.adminSetUserStatus(user.id, next, why.trim()), next ? "کاربر فعال شد." : "کاربر تعلیق شد.");
  }

  async function decide(kind: "deposit" | "withdrawal", item: AdminFinancialRequest, approve: boolean) {
    const why = window.prompt("Decision reason:", approve ? "Approved by administrator" : "Rejected by administrator");
    if (!why || why.trim().length < 3) return;
    const action = kind === "deposit"
      ? (approve ? () => api.adminApproveDeposit(item.request_id, why) : () => api.adminRejectDeposit(item.request_id, why))
      : (approve ? () => api.adminApproveWithdrawal(item.request_id, why) : () => api.adminRejectWithdrawal(item.request_id, why));
    await run(action, approve ? "درخواست تأیید شد." : "درخواست رد شد.");
  }

  async function adjust() {
    if (!selectedAccount || !/^\d+(\.\d+)?$/.test(amount) || Number(amount) <= 0 || reason.trim().length < 3) {
      setError("حساب، مبلغ مثبت و دلیل معتبر را وارد کن."); return;
    }
    await run(() => api.adminAdjust(selectedAccount, amount, direction, reason.trim()), "تعدیل موجودی با موفقیت ثبت شد.");
  }

  const pendingDeposits = deposits.filter((x) => x.status === "PENDING" || x.status === "PROCESSING").length;
  const pendingWithdrawals = withdrawals.filter((x) => x.status === "PENDING" || x.status === "PROCESSING").length;

  return <div className="min-h-full overflow-auto bg-plane text-ink">
    <header className="sticky top-0 z-20 flex flex-wrap items-center justify-between gap-3 border-b border-hairline bg-plane/95 px-5 py-3 backdrop-blur">
      <div><div className="text-[10px] uppercase tracking-[0.2em] text-accent">TENGINE / OPERATIONS</div><h1 className="mt-1 text-lg font-semibold">پنل مدیریت</h1></div>
      <div className="flex gap-2"><button className={button} onClick={() => void load()}>Refresh</button><button className={button} onClick={onBack}>بازگشت به بازار</button></div>
    </header>
    <main className="mx-auto max-w-[1400px] space-y-4 p-4 md:p-6">
      <nav className="flex flex-wrap gap-2">
        {([["overview","نمای کلی"],["users","کاربران و حساب‌ها"],["deposits","درخواست واریز"],["withdrawals","درخواست برداشت"]] as [Tab,string][]).map(([key,label]) =>
          <button key={key} className={tab === key ? primary : button} onClick={() => setTab(key)}>{label}</button>)}
      </nav>
      {error && <div role="alert" className="rounded-lg border border-critical/50 bg-critical/10 p-3 text-[12px] text-critical">{error}</div>}
      {notice && <div role="status" className="rounded-lg border border-good/40 bg-good/10 p-3 text-[12px] text-good">{notice}</div>}
      {tab === "overview" && <>
        <section className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {[["کاربران",users.length],["حساب‌ها",accounts.length],["واریزهای در انتظار",pendingDeposits],["برداشت‌های در انتظار",pendingWithdrawals]].map(([label,value]) =>
            <div className={panel} key={label}><div className="text-[11px] text-ink-3">{label}</div><div className="mt-2 text-2xl font-semibold tabular-nums">{value}</div></div>)}
        </section>
        <section className={panel}>
          <h2 className="mb-3 text-sm font-semibold">وضعیت سرویس</h2>
          <pre className="overflow-auto whitespace-pre-wrap text-[11px] leading-6 text-ink-2">{health ? JSON.stringify(health, null, 2) : "Loading…"}</pre>
        </section>
        <section className={panel}>
          <h2 className="mb-3 text-sm font-semibold">تعدیل موجودی مجازی</h2>
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-4">
            <label className="text-[11px] text-ink-3">حساب<select className={field+" mt-1"} value={selectedAccount} onChange={(e) => setSelectedAccount(e.target.value)}><option value="">انتخاب حساب</option>{accounts.map((a) => <option key={a.id} value={a.id}>{a.email} · {a.name} · {a.mode}</option>)}</select></label>
            <label className="text-[11px] text-ink-3">مبلغ<input className={field+" mt-1"} value={amount} onChange={(e) => setAmount(e.target.value)} inputMode="decimal"/></label>
            <label className="text-[11px] text-ink-3">نوع<select className={field+" mt-1"} value={direction} onChange={(e) => setDirection(e.target.value as "CREDIT"|"DEBIT")}><option value="CREDIT">افزایش موجودی</option><option value="DEBIT">کاهش موجودی</option></select></label>
            <label className="text-[11px] text-ink-3">دلیل<input className={field+" mt-1"} value={reason} onChange={(e) => setReason(e.target.value)}/></label>
          </div>
          <button className={primary+" mt-3"} disabled={busy || !selectedAccount} onClick={() => void adjust()}>{busy ? "در حال ثبت…" : "ثبت تعدیل موجودی"}</button>
          <p className="mt-2 text-[10px] text-ink-3">تمام تغییرات از مسیر مالی موتور ثبت می‌شوند؛ دیتابیس مستقیماً ویرایش نمی‌شود.</p>
        </section>
      </>}
      {tab === "users" && <section className={panel}>
        <h2 className="mb-3 text-sm font-semibold">کاربران و حساب‌های معاملاتی ({users.length})</h2>
        <div className="overflow-x-auto"><table className="w-full min-w-[760px] text-left text-[11px]"><thead className="text-ink-3"><tr><th className="p-2">ایمیل</th><th className="p-2">شناسه</th><th className="p-2">حساب‌ها</th><th className="p-2">دسترسی</th><th className="p-2">وضعیت</th><th className="p-2">عملیات</th></tr></thead><tbody>{users.map((u) => <tr key={u.id} className="border-t border-hairline"><td className="p-2">{u.email}</td><td className="p-2 font-mono text-ink-3">{u.id.slice(0,8)}…</td><td className="p-2">{u.accounts.map((a) => a.name+" ("+a.mode+")").join(", ") || "—"}</td><td className="p-2">{u.is_admin ? "Admin" : "User"}</td><td className="p-2">{u.is_active ? "فعال" : "تعلیق‌شده"}</td><td className="p-2"><button className={button} disabled={busy || u.is_admin} onClick={() => void changeStatus(u)}>{u.is_active ? "تعلیق" : "فعال‌سازی"}</button></td></tr>)}</tbody></table></div>
      </section>}
      {(["deposits","withdrawals"] as Tab[]).includes(tab) && <section className={panel}>
        <h2 className="mb-3 text-sm font-semibold">{tab === "deposits" ? "درخواست‌های واریز" : "درخواست‌های برداشت"}</h2>
        <Requests items={tab === "deposits" ? deposits : withdrawals} kind={tab === "deposits" ? "deposit" : "withdrawal"} busy={busy} onDecide={decide}/>
      </section>}
    </main>
  </div>;
}

function Requests({ items, kind, busy, onDecide }: { items: AdminFinancialRequest[]; kind: "deposit"|"withdrawal"; busy: boolean; onDecide: (kind: "deposit"|"withdrawal", item: AdminFinancialRequest, approve: boolean) => void }) {
  if (!items.length) return <p className="py-8 text-center text-[12px] text-ink-3">درخواستی ثبت نشده است.</p>;
  return <div className="overflow-x-auto"><table className="w-full min-w-[760px] text-left text-[11px]"><thead className="text-ink-3"><tr><th className="p-2">زمان</th><th className="p-2">شناسه حساب</th><th className="p-2">مبلغ</th><th className="p-2">وضعیت</th><th className="p-2">دلیل کاربر</th><th className="p-2">عملیات</th></tr></thead><tbody>{items.map((item) => <tr key={item.request_id} className="border-t border-hairline"><td className="p-2">{stamp(item.created_at_ns)}</td><td className="p-2 font-mono">{item.account_id.slice(0,8)}…</td><td className="p-2 tabular-nums">{item.amount}</td><td className="p-2">{item.status}</td><td className="max-w-[220px] truncate p-2">{item.reason}</td><td className="p-2"><div className="flex gap-1"><button className={button} disabled={busy || !["PENDING", "PROCESSING"].includes(item.status)} onClick={() => onDecide(kind,item,true)}>{item.status === "PROCESSING" ? "ادامه تأیید" : "تأیید"}</button><button className={button} disabled={busy || item.status !== "PENDING"} onClick={() => onDecide(kind,item,false)}>رد</button></div>{item.decision_reason && <p className="mt-1 max-w-[220px] text-[10px] text-ink-3">دلیل تصمیم: {item.decision_reason}</p>}</td></tr>)}</tbody></table></div>;
}
