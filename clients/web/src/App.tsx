import { useEffect, useState } from "react";
import { useStore } from "./store";
import { Header } from "./components/Header";
import { SignIn } from "./components/SignIn";
import { PriceChart } from "./components/PriceChart";
import { DepthLadder } from "./components/DepthLadder";
import { Tape } from "./components/Tape";
import { OrderTicket } from "./components/OrderTicket";
import { Blotters } from "./components/Blotters";
import { AccountPanel } from "./components/AccountPanel";
import { Admin } from "./components/Admin";
import { AdminEntry } from "./components/AdminEntry";
import { UserCenter } from "./components/UserCenter";

/** Depth and feed health have no event that announces every change, so they are polled. */
const BOOK_POLL_MS = 1_500;
const HEALTH_POLL_MS = 5_000;

function Banner() {
  const error = useStore((state) => state.error);
  const dismiss = useStore((state) => state.dismissError);

  useEffect(() => {
    if (!error) return;
    const timer = window.setTimeout(dismiss, 8_000);
    return () => window.clearTimeout(timer);
  }, [error, dismiss]);

  if (!error) return null;

  return (
    <div
      role="status"
      className="pointer-events-none fixed inset-x-0 top-14 z-50 flex justify-center px-4"
    >
      <div className="pointer-events-auto flex max-w-xl items-start gap-3 rounded-lg border border-critical/45 bg-critical/12 px-3 py-2 shadow-lg backdrop-blur">
        <span aria-hidden="true" className="mt-px text-critical">
          ■
        </span>
        <p className="flex-1 text-[12px] leading-relaxed text-ink">{error}</p>
        <button
          type="button"
          onClick={dismiss}
          className="text-[12px] text-ink-3 hover:text-ink"
          aria-label="Dismiss"
        >
          ✕
        </button>
      </div>
    </div>
  );
}

function Terminal() {
  const refreshBook = useStore((state) => state.refreshBook);
  const refreshHealth = useStore((state) => state.refreshHealth);
  // The ticket and the ladder share a price: clicking a level loads it into the ticket,
  // which is the single most common thing a trader does with a depth display.
  const [limitPrice, setLimitPrice] = useState("");

  useEffect(() => {
    const book = window.setInterval(() => void refreshBook(), BOOK_POLL_MS);
    const health = window.setInterval(() => void refreshHealth(), HEALTH_POLL_MS);
    return () => {
      window.clearInterval(book);
      window.clearInterval(health);
    };
  }, [refreshBook, refreshHealth]);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex items-center justify-between border-b border-hairline pr-3">
        <Header />
        <a href="/?user=1" className="rounded border border-hairline px-3 py-1.5 text-[11px] text-ink-2 hover:border-accent hover:text-ink">Profile & funds</a>
        <a href="/?admin=1" className="rounded border border-hairline px-3 py-1.5 text-[11px] text-ink-2 hover:border-accent hover:text-ink">Admin console</a>
      </div>
      <Banner />
      <main className="grid min-h-0 flex-1 gap-2 overflow-auto p-2 lg:grid-cols-[minmax(0,1fr)_20rem_17rem] lg:grid-rows-[minmax(14rem,1.35fr)_minmax(12rem,1fr)]">
        <div className="min-h-[18rem] lg:min-h-0">
          <PriceChart />
        </div>

        <div className="min-h-[22rem] lg:row-span-2 lg:min-h-0">
          <DepthLadder onPickPrice={setLimitPrice} />
        </div>

        {/* The rail scrolls as one column and its fixed panels keep their natural
            height, so a long ticket cannot squeeze the account summary into an
            unreadable sliver — which is what `flex` shrinking does by default. */}
        <div className="flex min-h-0 flex-col gap-2 overflow-y-auto lg:row-span-2">
          <div className="shrink-0">
            <OrderTicket limitPrice={limitPrice} onLimitPrice={setLimitPrice} />
          </div>
          <div className="shrink-0">
            <AccountPanel />
          </div>
          <div className="min-h-[14rem] flex-1">
            <Tape />
          </div>
        </div>

        <div className="min-h-[16rem] lg:min-h-0">
          <Blotters />
        </div>
      </main>
    </div>
  );
}

export function App() {
  const ready = useStore((state) => state.ready);
  const signedIn = useStore((state) => state.signedIn);
  const bootstrap = useStore((state) => state.bootstrap);

  useEffect(() => {
    void bootstrap();
  }, [bootstrap]);

  const params = new URLSearchParams(window.location.search);
  const adminView = params.get("admin") === "1";
  const userView = params.get("user") === "1";

  if (adminView) return <AdminEntry onBack={() => { window.location.href = "/"; }} />;

  if (!ready) {
    return (
      <div className="flex h-full items-center justify-center text-[12px] text-ink-3">
        Recovering session…
      </div>
    );
  }

  if (!signedIn) return <SignIn />;
  if (userView) return <UserCenter onBack={() => { window.location.href = "/"; }} />;
  return <Terminal />;
}
