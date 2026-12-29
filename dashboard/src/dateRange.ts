/** The dashboard's date filter: a trailing preset, or explicit first and last days. */

import type { DayPoint } from "./data";

export type Range =
  | { kind: "last"; days: number | null }
  | { kind: "between"; from: string; to: string };

/**
 * The days of `points` inside `range`. ISO days compare correctly as strings.
 * A custom range that does not overlap the series (after switching to a source
 * with other dates) selects nothing rather than silently widening.
 */
export function selectRange(points: DayPoint[], range: Range): DayPoint[] {
  if (range.kind === "between") {
    return points.filter((p) => p.day >= range.from && p.day <= range.to);
  }
  return range.days === null ? points : points.slice(Math.max(0, points.length - range.days));
}

/**
 * The custom range after the viewer edits one end. Editing one end past the
 * other drags the other along, so `from <= to` always holds.
 */
export function editRange(
  current: { from: string; to: string },
  end: "from" | "to",
  day: string,
): Range {
  const next = { ...current, [end]: day };
  if (next.from > next.to) return { kind: "between", from: day, to: day };
  return { kind: "between", ...next };
}
