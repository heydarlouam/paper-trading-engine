/** The small set of pieces every panel is built from. */

import type { ReactNode } from "react";

export function Panel({
  title,
  hint,
  actions,
  children,
  className = "",
  bodyClassName = "",
}: {
  title: string;
  hint?: string;
  actions?: ReactNode;
  children: ReactNode;
  className?: string;
  bodyClassName?: string;
}) {
  return (
    <section
      className={`flex min-h-0 flex-col overflow-hidden rounded-lg border border-hairline bg-surface ${className}`}
    >
      <header className="flex shrink-0 items-center justify-between gap-3 border-b border-hairline px-3 py-2">
        <div className="flex min-w-0 items-baseline gap-2">
          <h2 className="text-[11px] font-semibold tracking-[0.09em] text-ink-2 uppercase">
            {title}
          </h2>
          {hint && <span className="truncate text-[11px] text-ink-3">{hint}</span>}
        </div>
        {actions}
      </header>
      <div className={`min-h-0 flex-1 overflow-auto ${bodyClassName}`}>{children}</div>
    </section>
  );
}

export function Stat({
  label,
  value,
  sub,
  tone = "",
  title,
}: {
  label: string;
  value: string;
  sub?: string;
  tone?: string;
  title?: string;
}) {
  return (
    <div className="min-w-0" title={title}>
      <div className="truncate text-[10px] tracking-[0.08em] text-ink-3 uppercase">{label}</div>
      <div className={`tnum truncate text-[15px] leading-tight font-medium ${tone}`}>{value}</div>
      {sub && <div className="tnum truncate text-[11px] text-ink-3">{sub}</div>}
    </div>
  );
}

const TONES: Record<string, string> = {
  good: "border-good/40 bg-good/12 text-good",
  warning: "border-warning/40 bg-warning/12 text-warning",
  serious: "border-serious/40 bg-serious/12 text-serious",
  critical: "border-critical/45 bg-critical/14 text-critical",
  neutral: "border-hairline bg-raised text-ink-2",
  accent: "border-accent/40 bg-accent/12 text-accent",
};

/**
 * A status chip. It always carries a word and, where the state is not merely
 * informational, a glyph — because a status must never be legible by colour alone.
 */
export function Badge({
  tone = "neutral",
  icon,
  children,
  title,
}: {
  tone?: keyof typeof TONES | string;
  icon?: string;
  children: ReactNode;
  title?: string;
}) {
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-medium tracking-[0.05em] whitespace-nowrap uppercase ${TONES[tone] ?? TONES.neutral}`}
    >
      {icon && <span aria-hidden="true">{icon}</span>}
      {children}
    </span>
  );
}

export function Button({
  children,
  onClick,
  type = "button",
  variant = "default",
  disabled,
  className = "",
  title,
}: {
  children: ReactNode;
  onClick?: () => void;
  type?: "button" | "submit";
  variant?: "default" | "primary" | "ghost" | "buy" | "sell";
  disabled?: boolean;
  className?: string;
  title?: string;
}) {
  const variants: Record<string, string> = {
    default: "border-edge bg-raised text-ink hover:bg-hairline",
    primary: "border-accent bg-accent text-white hover:bg-accent-dim",
    ghost: "border-transparent bg-transparent text-ink-2 hover:bg-raised hover:text-ink",
    buy: "border-transparent text-white",
    sell: "border-transparent text-white",
  };
  const styles =
    variant === "buy"
      ? { backgroundColor: "var(--dir-up)" }
      : variant === "sell"
        ? { backgroundColor: "var(--dir-down)" }
        : undefined;

  return (
    <button
      type={type}
      title={title}
      onClick={onClick}
      disabled={disabled}
      style={styles}
      className={`rounded border px-2.5 py-1.5 text-[12px] font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 ${variants[variant]} ${className}`}
    >
      {children}
    </button>
  );
}

export function Field({
  label,
  children,
  hint,
}: {
  label: string;
  children: ReactNode;
  hint?: string;
}) {
  return (
    <label className="block">
      <span className="mb-1 block text-[10px] tracking-[0.08em] text-ink-3 uppercase">{label}</span>
      {children}
      {hint && <span className="mt-1 block text-[11px] text-ink-3">{hint}</span>}
    </label>
  );
}

export const inputClass =
  "tnum w-full rounded border border-edge bg-plane px-2 py-1.5 text-[13px] text-ink " +
  "placeholder:text-ink-3 focus:border-accent focus:outline-none";

export function Empty({ children }: { children: ReactNode }) {
  return (
    <div className="flex h-full min-h-24 items-center justify-center px-4 py-6 text-center text-[12px] text-ink-3">
      {children}
    </div>
  );
}
