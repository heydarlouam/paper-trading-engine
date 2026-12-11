/**
 * Sign in, or open an account.
 *
 * The account-mode choice is on this screen rather than buried in settings because it
 * is the one decision here that cannot be changed later by clicking something, and it
 * decides whether the risk gate will let you short. A cash account cannot borrow, so it
 * cannot sell what it does not own — which is exactly the refusal a new user would
 * otherwise hit on their first interesting order with no idea why.
 */

import { useState } from "react";
import { api, ApiError } from "../lib/api";
import { useStore } from "../store";
import { Button, Field, inputClass } from "./ui";

type Mode = "sign-in" | "open";

export function SignIn() {
  const bootstrap = useStore((state) => state.bootstrap);
  const [mode, setMode] = useState<Mode>("sign-in");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [account, setAccount] = useState<"CASH" | "MARGIN">("MARGIN");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (mode === "open") await api.register(email, password, account);
      else await api.login(email, password);
      await bootstrap();
    } catch (problem) {
      setError(problem instanceof ApiError ? problem.message : String(problem));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-full items-center justify-center p-6">
      <div className="w-full max-w-sm">
        <div className="mb-6 flex items-center gap-2.5">
          <svg viewBox="0 0 32 32" className="h-8 w-8" aria-hidden="true">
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
          <div>
            <h1 className="text-[16px] font-semibold tracking-tight">tengine</h1>
            <p className="text-[11px] text-ink-3">
              Paper trading over a deterministic, event-sourced engine
            </p>
          </div>
        </div>

        <form
          onSubmit={submit}
          className="space-y-3 rounded-lg border border-hairline bg-surface p-4"
        >
          <div className="flex gap-1 rounded border border-hairline bg-plane p-0.5">
            {(["sign-in", "open"] as Mode[]).map((option) => (
              <button
                key={option}
                type="button"
                onClick={() => setMode(option)}
                className={`flex-1 rounded px-2 py-1.5 text-[12px] transition-colors ${
                  mode === option ? "bg-raised text-ink" : "text-ink-3 hover:text-ink-2"
                }`}
              >
                {option === "sign-in" ? "Sign in" : "Open an account"}
              </button>
            ))}
          </div>

          <Field label="Email">
            <input
              className={inputClass}
              type="email"
              autoComplete="username"
              required
              value={email}
              onChange={(event) => setEmail(event.target.value)}
              placeholder="you@example.com"
            />
          </Field>

          <Field
            label="Password"
            hint={mode === "open" ? "At least eight characters." : undefined}
          >
            <input
              className={inputClass}
              type="password"
              autoComplete={mode === "open" ? "new-password" : "current-password"}
              required
              minLength={mode === "open" ? 8 : undefined}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              placeholder="••••••••"
            />
          </Field>

          {mode === "open" && (
            <Field
              label="Account type"
              hint={
                account === "CASH"
                  ? "Cannot borrow, so it cannot short or be margin-called."
                  : "Reg-T leverage, and can sell short. Can also be liquidated."
              }
            >
              <div className="flex gap-1 rounded border border-edge bg-plane p-0.5">
                {(["CASH", "MARGIN"] as const).map((option) => (
                  <button
                    key={option}
                    type="button"
                    onClick={() => setAccount(option)}
                    className={`flex-1 rounded px-2 py-1.5 text-[12px] transition-colors ${
                      account === option ? "bg-raised text-ink" : "text-ink-3 hover:text-ink-2"
                    }`}
                  >
                    {option === "CASH" ? "Cash" : "Margin"}
                  </button>
                ))}
              </div>
            </Field>
          )}

          {error && (
            <p className="rounded border border-critical/40 bg-critical/10 px-2 py-1.5 text-[12px] text-critical">
              {error}
            </p>
          )}

          <Button type="submit" variant="primary" disabled={busy} className="w-full">
            {busy ? "Working…" : mode === "open" ? "Open account" : "Sign in"}
          </Button>
        </form>

        <div className="mt-4 text-center"><a href="/?admin=1" className="text-[11px] text-ink-3 hover:text-ink">ورود به پنل مدیریت</a></div>

        <p className="mt-4 text-[11px] leading-relaxed text-ink-3">
          Every account opens with a funded balance, posted through the ledger as a real
          double-entry transaction rather than written into a cache. Two accounts placing
          limit orders at each other will trade with each other — that is what the order
          book panel is showing.
        </p>
      </div>
    </div>
  );
}
