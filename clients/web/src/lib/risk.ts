/**
 * Labels for the day-trading regime and the day-trade buying-power figure.
 *
 * The figure is named for what it is. The engine's `intraday_margin` regime is a simulator
 * approximation: it does not implement FINRA Rule 4210's intraday margin deficit test, so
 * the label must not read as compliance. Order acceptance does not use this figure at all.
 */

export const DEMO_INTRADAY_LABEL = "Demo Intraday Buying Power";

export const DEMO_INTRADAY_NOTE =
  "Simulator approximation. Not the FINRA Rule 4210 intraday margin test, which this engine " +
  "does not implement. Order acceptance uses overnight buying power, not this figure.";

export function regimeLabel(regime: string): string {
  switch (regime) {
    case "intraday_margin":
      return "demo intraday · not FINRA 4210";
    case "legacy_pdt":
      return "legacy pattern-day-trader rule";
    case "unrestricted":
      return "unrestricted (simulator)";
    default:
      return regime.toLowerCase().replace(/_/g, " ");
  }
}
