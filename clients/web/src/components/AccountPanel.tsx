/**
 * Balances, margin health, and performance.
 *
 * Two things here are worth more than the numbers themselves.
 *
 * The **margin state** is a badge with a word and a glyph, never a colour alone, and it
 * names the state the backend's FSM is actually in — HEALTHY, AT RISK, MARGIN CALL,
 * LIQUIDATING — rather than a derived traffic light. A trader who sees LIQUIDATING needs
 * to know the machine has already started, not that something is "bad".
 *
 * The **performance ratios** carry the backend's `is_significant` flag through to the
 * surface. A Sharpe computed from five observations looks exactly as authoritative as
 * one computed from five hundred, and the honest thing to do with that is say so.
 */

import { useStore } from "../store";
import { directionClass, marginRatio, money, signedMoney } from "../lib/format";
import { performanceFigures } from "../lib/performance";
import { Badge, Empty, Panel, Stat } from "./ui";

const MARGIN_TONE: Record<string, { tone: string; icon: string }> = {
  HEALTHY: { tone: "good", icon: "●" },
  AT_RISK: { tone: "warning", icon: "▲" },
  MARGIN_CALL: { tone: "serious", icon: "▲" },
  LIQUIDATING: { tone: "critical", icon: "■" },
};

export function AccountPanel() {
  const balances = useStore((state) => state.balances);
  const risk = useStore((state) => state.risk);
  const metrics = useStore((state) => state.metrics);
  const figures = metrics ? performanceFigures(metrics) : null;

  const state = risk?.state ?? "HEALTHY";
  const badge = MARGIN_TONE[state] ?? MARGIN_TONE.HEALTHY!;

  return (
    <Panel
      title="Account"
      hint="CFD demo"
      bodyClassName="p-3 space-y-3"
      actions={
        risk ? (
          <Badge tone={badge.tone} icon={badge.icon} title={`Margin state: ${state}`}>
            {state.replace("_", " ")}
          </Badge>
        ) : null
      }
    >
      {!balances ? (
        <Empty>Loading.</Empty>
      ) : (
        <>
          <div className="grid grid-cols-2 gap-3">
            <Stat label="Equity" value={money(balances.equity)} />
            <Stat
              label="Floating PnL"
              value={signedMoney(balances.unrealized_pnl)}
              tone={directionClass(balances.unrealized_pnl)}
            />
            <Stat label="Balance" value={money(balances.balance)} />
            <Stat
              label="Realised PnL"
              value={signedMoney(balances.realized_pnl)}
              tone={directionClass(balances.realized_pnl)}
            />
          </div>

          {risk && (
            <div className="grid grid-cols-2 gap-3 border-t border-hairline pt-3">
              <Stat label="Used margin" value={money(risk.used_margin)} />
              <Stat
                label="Free margin"
                value={money(risk.free_margin)}
                tone={Number(risk.free_margin) < 0 ? "down" : ""}
              />
              <Stat label="Maintenance" value={money(risk.maintenance_requirement)} />
              <Stat
                label="Margin level"
                value={marginRatio(risk.margin_level_bps)}
                sub={risk.stale_marks ? "some marks stale" : undefined}
                tone={risk.stale_marks ? "text-warning" : ""}
                title={
                  risk.stale_marks
                    ? "At least one position has no fresh executable quote"
                    : undefined
                }
              />
            </div>
          )}

          {metrics && (
            <div className="border-t border-hairline pt-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="text-[10px] tracking-[0.08em] text-ink-3 uppercase">
                  Performance
                </span>
                {!metrics.is_significant && (
                  <Badge
                    tone="warning"
                    icon="▲"
                    title="Too few observations for these ratios to mean anything. They are shown so the number of periods is visible, not so the Sharpe can be quoted."
                  >
                    {metrics.periods} period{metrics.periods === 1 ? "" : "s"}
                  </Badge>
                )}
              </div>
              {/* Two columns, not four: at rail width four puts "+0.02%" through an
                  ellipsis, and a truncated number is worse than a taller panel. */}
              <div className="grid grid-cols-2 gap-3">
                <Stat
                  label="Return"
                  value={figures!.totalReturn}
                  tone={directionClass(metrics.total_return)}
                />
                <Stat label="Sharpe" value={figures!.sharpe} />
                <Stat label="Sortino" value={figures!.sortino} />
                <Stat
                  label="Max DD"
                  value={figures!.maxDrawdown}
                  tone={metrics.max_drawdown > 0 ? "down" : ""}
                />
              </div>
            </div>
          )}
        </>
      )}
    </Panel>
  );
}
