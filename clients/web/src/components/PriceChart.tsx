/**
 * The price chart.
 *
 * One series, one axis. The line plots the midpoint of executable Bid/Ask quotes only.
 * Last-trade prints are displayed separately and never replace or contaminate the quote
 * series. Neither midpoint nor last trade is an executable price for order fills.
 *
 * Markers are this account's own executions. They are the reason the chart earns its
 * space: a price line alone is available from any data provider, but a price line with
 * your fills on it answers the question you actually have.
 *
 * The series is built from the live stream, so it starts empty and grows. That is
 * stated in the empty state rather than papered over with a fabricated history — this
 * system records market data to DuckDB but does not yet serve it back as bars, and
 * inventing a candle from nothing would be exactly the kind of flattering fiction the
 * rest of the project refuses.
 */

import { useEffect, useRef } from "react";
import {
  AreaSeries,
  ColorType,
  createChart,
  createSeriesMarkers,
  LineStyle,
  type IChartApi,
  type ISeriesApi,
  type ISeriesMarkersPluginApi,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from "lightweight-charts";
import { useStore } from "../store";
import { price as fmtPrice } from "../lib/format";
import { Empty, Panel } from "./ui";

function cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

export function PriceChart() {
  const series = useStore((state) => state.series);
  const markers = useStore((state) => state.markers);
  const symbol = useStore((state) => state.symbol);
  const lastTrade = useStore((state) => state.lastTrade);

  const host = useRef<HTMLDivElement | null>(null);
  const chart = useRef<IChartApi | null>(null);
  const line = useRef<ISeriesApi<"Area"> | null>(null);
  const pins = useRef<ISeriesMarkersPluginApi<Time> | null>(null);
  const applied = useRef(0);

  useEffect(() => {
    const container = host.current;
    if (!container) return;

    const accent = cssVar("--color-accent", "#3987e5");
    const instance = createChart(container, {
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: cssVar("--color-ink-3", "#898781"),
        fontSize: 11,
        fontFamily: 'system-ui, -apple-system, "Segoe UI", sans-serif',
        attributionLogo: false,
      },
      // Recessive chrome: the grid is a hairline that the eye can ignore.
      grid: {
        vertLines: { color: cssVar("--color-hairline", "#2c2c2a"), style: LineStyle.Solid },
        horzLines: { color: cssVar("--color-hairline", "#2c2c2a"), style: LineStyle.Solid },
      },
      rightPriceScale: { borderColor: cssVar("--color-edge", "#383835") },
      timeScale: {
        borderColor: cssVar("--color-edge", "#383835"),
        timeVisible: true,
        secondsVisible: true,
      },
      crosshair: {
        vertLine: { color: cssVar("--color-edge", "#383835"), labelBackgroundColor: accent },
        horzLine: { color: cssVar("--color-edge", "#383835"), labelBackgroundColor: accent },
      },
      autoSize: true,
    });

    const area = instance.addSeries(AreaSeries, {
      lineColor: accent,
      lineWidth: 2,
      topColor: "rgba(57, 135, 229, 0.22)",
      bottomColor: "rgba(57, 135, 229, 0.01)",
      priceLineVisible: false,
      lastValueVisible: true,
    });

    chart.current = instance;
    line.current = area;
    pins.current = createSeriesMarkers(area, []);
    applied.current = 0;

    return () => {
      instance.remove();
      chart.current = null;
      line.current = null;
      pins.current = null;
    };
  }, []);

  // A symbol change empties the series in the store, which resets the applied cursor
  // and makes the next effect run a full setData rather than an update.
  useEffect(() => {
    applied.current = 0;
    line.current?.setData([]);
    pins.current?.setMarkers([]);
  }, [symbol]);

  useEffect(() => {
    const area = line.current;
    if (!area) return;

    if (applied.current === 0 || series.length < applied.current) {
      area.setData(series.map((point) => ({ time: point.time as UTCTimestamp, value: point.value })));
      if (series.length > 0) chart.current?.timeScale().fitContent();
    } else {
      // Only the tail is new. `update` also accepts a point at the same timestamp as the
      // last one, which is how a second tick inside the same second replaces it.
      for (const point of series.slice(applied.current - 1)) {
        area.update({ time: point.time as UTCTimestamp, value: point.value });
      }
    }
    applied.current = series.length;
  }, [series]);

  useEffect(() => {
    const plugin = pins.current;
    if (!plugin) return;
    const pinned: SeriesMarker<Time>[] = markers.map((marker) => ({
      time: marker.time as UTCTimestamp,
      position: marker.side === "BUY" ? "belowBar" : "aboveBar",
      shape: marker.side === "BUY" ? "arrowUp" : "arrowDown",
      color: marker.side === "BUY" ? cssVar("--dir-up", "#199e70") : cssVar("--dir-down", "#e66767"),
      // The glyph and the text both say which way the trade went, so the marker does
      // not depend on its colour being distinguishable.
      text: `${marker.side === "BUY" ? "B" : "S"} ${marker.quantity} @ ${fmtPrice(marker.price)}`,
    }));
    plugin.setMarkers(pinned);
  }, [markers]);

  const last = series[series.length - 1];
  const first = series[0];
  const change = last && first ? last.value - first.value : 0;

  return (
    <Panel
      title="Price"
      hint={symbol}
      className="h-full min-h-0"
      bodyClassName="relative"
      actions={
        <div className="flex items-baseline gap-3">
          {last && (
            <span className="tnum text-[12px] text-ink-2">
              Mid {fmtPrice(String(last.value))}
              <span
                className="ml-1 text-[10px]"
                style={{ color: change >= 0 ? "var(--dir-up)" : "var(--dir-down)" }}
              >
                {change >= 0 ? "+" : "−"}{fmtPrice(String(Math.abs(change)))}
              </span>
            </span>
          )}
          {lastTrade && (
            <span className="tnum text-[12px] text-ink-3">Last {fmtPrice(lastTrade)}</span>
          )}
        </div>
      }
    >
      <div ref={host} className="absolute inset-0" />
      {series.length === 0 && (
        <div className="absolute inset-0">
          <Empty>
            The line uses quote midpoint only. Push an external Bid/Ask quote, or run the
            app with its configured feed, and it will fill in.
          </Empty>
        </div>
      )}
    </Panel>
  );
}
