import { useEffect, useState } from "react";
import { api, ApiError, isSignedIn, signOut } from "../lib/api";
import { useStore } from "../store";
import { Admin } from "./Admin";
import { Button, Field, inputClass } from "./ui";

type Mode = "login" | "register";

function message(error: unknown): string {
  return error instanceof ApiError ? error.message : error instanceof Error ? error.message : "Request failed";
}

export function AdminEntry({ onBack }: { onBack: () => void }) {
  const bootstrap = useStore((state) => state.bootstrap);
  const [mode, setMode] = useState<Mode>("login");
  const [authorized, setAuthorized] = useState(false);
  const [checking, setChecking] = useState(isSignedIn());
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [registrationKey, setRegistrationKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let alive = true;
    if (!isSignedIn()) { setChecking(false); return; }
    void (async () => {
      try {
        const user = await api.me();
        if (!alive) return;
        if (!user.is_admin) {
          signOut();
          return;
        }
        // A restored administrator session needs the same shared event stream as
        // a fresh login; otherwise financial queues stay stale after page reload.
        await bootstrap();
        if (alive) setAuthorized(true);
      } catch {
        if (alive) signOut();
      } finally {
        if (alive) setChecking(false);
      }
    })();
    return () => { alive = false; };
  }, []);

  async function submit(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); setError("");
    try {
      if (mode === "register") await api.adminRegister(email, password, registrationKey);
      else await api.adminLogin(email, password);
      // Establish the shared authenticated event stream for this freshly logged-in
      // administrator. Without this bootstrap, live financial queue refresh only
      // works after a full page reload when the admin session was just created.
      await bootstrap();
      setAuthorized(true);
    } catch (problem) { setError(message(problem)); }
    finally { setBusy(false); }
  }

  if (checking) return <div className="flex h-full items-center justify-center text-[12px] text-ink-3">Checking administrator session…</div>;
  if (authorized) return <Admin onBack={onBack} />;

  return <div className="flex min-h-full items-center justify-center bg-plane p-6 text-ink">
    <div className="w-full max-w-sm">
      <div className="mb-5"><div className="text-[10px] uppercase tracking-[0.2em] text-accent">TENGINE / SECURE ACCESS</div><h1 className="mt-2 text-xl font-semibold">ورود مدیریت</h1><p className="mt-1 text-[12px] text-ink-3">این بخش مستقل از ورود کاربران عادی است.</p></div>
      <form onSubmit={submit} className="space-y-3 rounded-lg border border-hairline bg-surface p-4">
        <div className="flex gap-1 rounded border border-hairline bg-plane p-0.5">
          {(["login", "register"] as Mode[]).map((option) => <button key={option} type="button" onClick={() => { setMode(option); setError(""); }} className={`flex-1 rounded px-2 py-1.5 text-[12px] ${mode === option ? "bg-raised text-ink" : "text-ink-3 hover:text-ink-2"}`}>{option === "login" ? "ورود ادمین" : "ثبت‌نام ادمین"}</button>)}
        </div>
        <Field label="ایمیل"><input className={inputClass} type="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="admin@example.com" /></Field>
        <Field label="رمز عبور" hint={mode === "register" ? "حداقل ۸ کاراکتر" : undefined}><input className={inputClass} type="password" required minLength={mode === "register" ? 8 : undefined} autoComplete={mode === "register" ? "new-password" : "current-password"} value={password} onChange={(e) => setPassword(e.target.value)} /></Field>
        {mode === "register" && <Field label="کلید محرمانه ثبت‌نام"><input className={inputClass} type="password" autoComplete="off" required value={registrationKey} onChange={(e) => setRegistrationKey(e.target.value)} /></Field>}
        {error && <p role="alert" className="rounded border border-critical/40 bg-critical/10 px-2 py-1.5 text-[12px] text-critical">{error}</p>}
        <Button type="submit" variant="primary" disabled={busy} className="w-full">{busy ? "در حال بررسی…" : mode === "register" ? "ایجاد حساب ادمین" : "ورود به پنل مدیریت"}</Button>
      </form>
      <button type="button" onClick={onBack} className="mt-4 text-[12px] text-ink-3 hover:text-ink">بازگشت به بازار</button>
      <p className="mt-3 text-[10px] leading-relaxed text-ink-3">ثبت‌نام فقط زمانی فعال است که کلید محرمانه در تنظیمات سرور تعریف شده باشد. این کلید در مرورگر ذخیره نمی‌شود.</p>
    </div>
  </div>;
}
