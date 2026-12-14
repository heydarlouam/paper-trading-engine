export interface TickPoint {
  time: number;
  value: number;
}
export interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}
export interface Timeframe {
  id: string;
  label: string;
  seconds: number;
}
export const TIMEFRAMES: Timeframe[] = [
  { id: "1m", label: "1m", seconds: 60 },
  { id: "2m", label: "2m", seconds: 120 },
  { id: "3m", label: "3m", seconds: 180 },
  { id: "4m", label: "4m", seconds: 240 },
  { id: "5m", label: "5m", seconds: 300 },
  { id: "6m", label: "6m", seconds: 360 },
  { id: "10m", label: "10m", seconds: 600 },
  { id: "12m", label: "12m", seconds: 720 },
  { id: "15m", label: "15m", seconds: 900 },
  { id: "20m", label: "20m", seconds: 1200 },
  { id: "30m", label: "30m", seconds: 1800 },
  { id: "1H", label: "1H", seconds: 3600 },
  { id: "2H", label: "2H", seconds: 7200 },
  { id: "3H", label: "3H", seconds: 10800 },
  { id: "4H", label: "4H", seconds: 14400 },
  { id: "6H", label: "6H", seconds: 21600 },
  { id: "8H", label: "8H", seconds: 28800 },
  { id: "1D", label: "1D", seconds: 86400 },
  { id: "1W", label: "1W", seconds: 604800 },
  { id: "1M", label: "1M", seconds: 2592000 },
];
export function buildCandles(points: readonly TickPoint[], timeframe: Timeframe): Candle[] {
  if (!Number.isSafeInteger(timeframe.seconds) || timeframe.seconds <= 0) return [];
  const buckets = new Map<number, Candle>();
  for (const point of points) {
    if (!Number.isFinite(point.time) || !Number.isFinite(point.value)) continue;
    let time: number;
    if (timeframe.id === "1M") {
      const date = new Date(point.time * 1000);
      time = Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), 1) / 1000;
    } else if (timeframe.id === "1W") {
      const mondayOffset = 3 * 86400;
      time = Math.floor((point.time + mondayOffset) / timeframe.seconds) * timeframe.seconds - mondayOffset;
    } else {
      time = Math.floor(point.time / timeframe.seconds) * timeframe.seconds;
    }
    const candle = buckets.get(time);
    if (!candle) {
      buckets.set(time, { time, open: point.value, high: point.value, low: point.value, close: point.value });
    } else {
      candle.high = Math.max(candle.high, point.value);
      candle.low = Math.min(candle.low, point.value);
      candle.close = point.value;
    }
  }
  return [...buckets.values()].sort((a, b) => a.time - b.time);
}
