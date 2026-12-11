/**
 * The one place performance figures become display strings.
 *
 * Both the dashboard and the User Center call this with the same backend `Metrics`, so the
 * two cannot disagree about a figure or about whether it is shown. The gate follows the
 * backend's `is_significant` (at least 30 observation periods). Sharpe, Sortino and the
 * annualised return are extrapolations and are hidden below it. Observed figures are not.
 */
import { gatedByThisSample, percent, ratio } from "./format.ts";
import type { Metrics } from "./types";

export interface PerformanceFigures {
  sample: string;
  totalReturn: string;
  annualisedReturn: string;
  volatility: string;
  sharpe: string;
  sortino: string;
  maxDrawdown: string;
  maxDrawdownAmount: string;
  winRate: string;
}

export function performanceFigures(metrics: Metrics): PerformanceFigures {
  const significant = metrics.is_significant;
  return {
    sample: `${metrics.periods} period${metrics.periods === 1 ? "" : "s"} · ${
      significant ? "significant sample" : "limited sample"
    }`,
    totalReturn: percent(metrics.total_return),
    annualisedReturn: gatedByThisSample(metrics.annualized_return, significant, (v) => percent(v)),
    volatility: percent(metrics.volatility),
    sharpe: gatedByThisSample(metrics.sharpe, significant, (v) => ratio(v)),
    sortino: gatedByThisSample(metrics.sortino, significant, (v) => ratio(v)),
    maxDrawdown: percent(-Math.abs(metrics.max_drawdown)),
    maxDrawdownAmount: metrics.max_drawdown_amount,
    winRate: `${(metrics.win_rate * 100).toFixed(2)}%`,
  };
}
