/**
 * Live quote chart with selectable candle intervals.
 *
 * The current API streams quote ticks but does not yet expose historical OHLC bars.
 * Candles are therefore aggregated from the bounded live tick buffer; the UI states
 * this explicitly and never fabricates candles for periods without observations.
 */
import { useEffect, useRef, useState } from "react";
import {
  CandlestickSeries,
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
import { buildCandles, TIMEFRAMES } from "../lib/candles";
import { Empty, Panel } from "./ui";

function cssVar(name: string, fallback: string): string {
  const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return value || fallback;
}

export function PriceChart() {
  const series = useStore((state) => state.series);
  const markers = useStore((state) => state.markers);
  const symbol = useStore((state) => state.symbol);
  const quote = useStore((state) => state.quote);
  const lastTrade = useStore((state) => state.lastTrade);
  const [timeframe, setTimeframe] = useState("15m");
  const fitted = useRef(false);
  const previousTimeframe = useRef(timeframe);

  const host = useRef<HTMLDivElement | null>(null);
  const chart = useRef<IChartApi | null>(null);
  const candles = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const pins = useRef<ISeriesMarkersPluginApi<Time> | null>(null);

  const selected = TIMEFRAMES.find((item) => item.id === timeframe) ?? TIMEFRAMES[8];
  const candleData = buildCandles(series, selected);

  useEffect(() => {
    const container = host.current;
    if (!container) return;
    const instance = createChart(container, {
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: cssVar("--color-ink-3", "#898781"),
        fontSize: 11,
        fontFamily: 'system-ui, -apple-system, "Segoe UI", sans-serif',
        attributionLogo: false,
      },
      grid: {
        vertLines: { color: cssVar("--color-hairline", "#2c2c2a"), style: LineStyle.Solid },
        horzLines: { color: cssVar("--color-hairline", "#2c2c2a"), style: LineStyle.Solid },
      },
      rightPriceScale: { borderColor: cssVar("--color-edge", "#383835") },
      timeScale: {
        borderColor: cssVar("--color-edge", "#383835"),
        timeVisible: true,
        secondsVisible: false,
      },
      crosshair: {
        vertLine: { color: cssVar("--color-edge", "#383835"), labelBackgroundColor: cssVar("--color-accent", "#3987e5") },
        horzLine: { color: cssVar("--color-edge", "#383835"), labelBackgroundColor: cssVar("--color-accent", "#3987e5") },
      },
      autoSize: true,
    });
    const candleSeries = instance.addSeries(CandlestickSeries, {
      upColor: cssVar("--dir-up", "#199e70"),
      downColor: cssVar("--dir-down", "#e66767"),
      borderUpColor: cssVar("--dir-up", "#199e70"),
      borderDownColor: cssVar("--dir-down", "#e66767"),
      wickUpColor: cssVar("--dir-up", "#199e70"),
      wickDownColor: cssVar("--dir-down", "#e66767"),
      priceLineVisible: true,
      lastValueVisible: true,
    });
    chart.current = instance;
    candles.current = candleSeries;
    pins.current = createSeriesMarkers(candleSeries, []);
    return () => {
      instance.remove();
      chart.current = null;
      candles.current = null;
      pins.current = null;
    };
  }, []);

  useEffect(() => {
    candles.current?.setData(
      candleData.map((item) => ({
        time: item.time as UTCTimestamp,
        open: item.open,
        high: item.high,
        low: item.low,
        close: item.close,
      })),
    );
    if (candleData.length > 0 && !fitted.current) {\n      chart.current?.timeScale().fitContent();\n      fitted.current = true;\n    }
  }, [series, timeframe]);

  useEffect(() => {
    if (previousTimeframe.current !== timeframe) {
      chart.current?.timeScale().fitContent();
      previousTimeframe.current = timeframe;
    }
  }, [timeframe]);

  useEffect(() => {
    fitted.current = false;
  }, [symbol]);

  useEffect(() => {
    const plugin = pins.current;
    if (!plugin) return;
    const pinned: SeriesMarker<Time>[] = markers.map((marker) => ({
      time: (Math.floor(marker.time / selected.seconds) * selected.seconds) as UTCTimestamp,
      position: marker.side === "BUY" ? "belowBar" : "aboveBar",
      shape: marker.side === "BUY" ? "arrowUp" : "arrowDown",
      color: marker.side === "BUY" ? cssVar("--dir-up", "#199e70") : cssVar("--dir-down", "#e66767"),
      text: `${marker.side === "BUY" ? "B" : "S"} ${marker.quantity} @ ${fmtPrice(marker.price)}`,
    }));
    plugin.setMarkers(pinned);
  }, [markers, timeframe]);

  return (
    <Panel
      title={symbol}
      hint={selected.label}
      className="h-full min-h-0"
      bodyClassName="relative"
      actions={
        <div className="flex items-center gap-2">
          {quote?.bid && <span className="tnum text-[11px] down">Bid {fmtPrice(quote.bid)}</span>}
          {quote?.ask && <span className="tnum text-[11px] up">Ask {fmtPrice(quote.ask)}</span>}
          <select
            aria-label="Chart timeframe"
            value={timeframe}
            onChange={(event) => setTimeframe(event.target.value)}
            className="rounded border border-edge bg-raised px-2 py-1 text-[11px] text-ink"
          >
            {TIMEFRAMES.map((item) => (
              <option key={item.id} value={item.id}>{item.label}</option>
            ))}
          </select>
        </div>
      }
    >
      <div ref={host} className="absolute inset-0" />
      {candleData.length === 0 && (
        <div className="absolute inset-0">
          <Empty>
            Waiting for live Bid/Ask quotes. Historical candles are not available yet; this chart builds OHLC candles from the live quote buffer.
          </Empty>
        </div>
      )}
      {lastTrade && (
        <div className="pointer-events-none absolute bottom-2 left-3 rounded bg-plane/80 px-2 py-1 text-[10px] text-ink-3">
          Last trade {fmtPrice(lastTrade)} · Midpoint candles
        </div>
      )}
    </Panel>
  );
}
