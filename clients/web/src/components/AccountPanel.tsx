/**
 * Account overview.
 *
 * Monetary values remain server-owned decimal strings. The panel only formats them;
 * margin ratios preserve the backend's null semantics when no exposure exists.
 */
import { useStore } from "../store";
import { directionClass, marginRatio, money, signedMoney } from "../lib/format";
import { performanceFigures } from "../lib/performance";
import { Badge, Empty, Panel, Stat } from "./ui";

export function AccountPanel() {
  const balances = useStore((state) => state.balances);
  const risk = useStore((state) => state.risk);
  const metrics = useStore((state) => state.metrics);
  const figures = metrics ? performanceFigures(metrics) : null;

  return (
    <Panel title="Account" hint="Demo account" bodyClassName="p-3 space-y-3">
      {!balances ? (
        <Empty>Loading account valuation.</Empty>
      ) : (
        <>
          <div className="grid grid-cols-2 gap-3">
            <Stat label="Balance" value={money(balances.balance)} />
            <Stat label="Equity" value={money(balances.equity)} />
          </div>
          <div className="grid grid-cols-2 gap-3 border-t border-hairline pt-3">
            <Stat
              label="Floating PnL"
              value={signedMoney(balances.unrealized_pnl)}
              tone={directionClass(balances.unrealized_pnl)}
            />
            <Stat
              label="Realised PnL"
              value={signedMoney(balances.realized_pnl)}
              tone={directionClass(balances.realized_pnl)}
            />
          </div>
          {risk && (
            <div className="grid grid-cols-2 gap-3 border-t border-hairline pt-3">
              <Stat label="Margin" value={money(risk.used_margin)} />
              <Stat
                label="Free margin"
                value={money(risk.free_margin)}
                tone={Number(risk.free_margin) < 0 ? "down" : ""}
              />
              <div className="col-span-2 rounded-md border border-hairline bg-panel-2 px-3 py-2">
                <div className="flex items-center justify-between gap-3">
                  <span className="text-[11px] text-ink-3">Margin level</span>
                  <strong className="tnum text-[15px] text-ink">
                    {marginRatio(risk.margin_level_bps)}
                  </strong>
                </div>
              </div>
              {risk.stale_marks && (
                <p role="status" className="col-span-2 text-[11px] text-warning">
                  Stale market data — valuation uses the last known quote. Stop Out waits for a fresh quote.
                </p>
              )}
            </div>
          )}
          {metrics && figures && (
            <div className="border-t border-hairline pt-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="text-[10px] tracking-[0.08em] text-ink-3 uppercase">Performance</span>
                {!metrics.is_significant && (
                  <Badge tone="warning" icon="▲" title="Too few observations for these ratios to be meaningful.">
                    {metrics.periods} period{metrics.periods === 1 ? "" : "s"}
                  </Badge>
                )}
              </div>
              <div className="grid grid-cols-2 gap-3">
                <Stat label="Return" value={figures.totalReturn} tone={directionClass(metrics.total_return)} />
                <Stat label="Sharpe" value={figures.sharpe} />
                <Stat label="Sortino" value={figures.sortino} />
                <Stat label="Max DD" value={figures.maxDrawdown} tone={metrics.max_drawdown > 0 ? "down" : ""} />
              </div>
            </div>
          )}
        </>
      )}
    </Panel>
  );
}
