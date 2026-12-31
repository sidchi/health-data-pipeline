/**
 * Pairing one day's sleep or strain with a recovery `lag` days later.
 *
 * Which lag is "causal" follows from how the pipeline dates records
 * (docs/time.md): a sleep and the recovery computed from it are both dated by
 * the wake-up, so the night's own recovery is lag 0. Day strain builds up
 * during the day, so the first recovery it can affect is the next one, lag 1.
 */

import type { DayPoint } from "./data";

export const LAGS = [0, 1, 2, 3] as const;
export type Lag = (typeof LAGS)[number];

/** Below this many pairs a correlation coefficient is mostly noise, so none is shown. */
export const MIN_PAIRS_FOR_R = 7;

export type Driver = "sleepHours" | "strain";

export interface Pair {
  /** Day of the sleep or strain. */
  day: string;
  recoveryDay: string;
  x: number;
  recovery: number;
}

/**
 * `points` must hold one entry per calendar day (as `toSeries` returns), so that
 * `i + lag` is exactly `lag` days later. Both days have to be inside `points`,
 * which makes a date filter apply to both ends of a pair.
 */
export function lagPairs(points: readonly DayPoint[], driver: Driver, lag: Lag): Pair[] {
  return points.flatMap((p, i) => {
    const later = points[i + lag];
    const x = p[driver];
    if (x === null || later === undefined || later.recovery === null) return [];
    return [{ day: p.day, recoveryDay: later.day, x, recovery: later.recovery }];
  });
}

/** Pearson's r, or null with too few pairs or when either side never varies. */
export function pearson(pairs: readonly Pair[], minPairs = MIN_PAIRS_FOR_R): number | null {
  const n = pairs.length;
  if (n < Math.max(2, minPairs)) return null;
  const meanX = pairs.reduce((sum, p) => sum + p.x, 0) / n;
  const meanY = pairs.reduce((sum, p) => sum + p.recovery, 0) / n;
  let xy = 0;
  let xx = 0;
  let yy = 0;
  for (const p of pairs) {
    xy += (p.x - meanX) * (p.recovery - meanY);
    xx += (p.x - meanX) ** 2;
    yy += (p.recovery - meanY) ** 2;
  }
  if (xx === 0 || yy === 0) return null;
  // Rounding error can push a perfect correlation just past 1.
  return Math.max(-1, Math.min(1, xy / Math.sqrt(xx * yy)));
}
