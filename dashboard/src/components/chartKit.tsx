import type { ReactElement } from "react";
import { ResponsiveContainer } from "recharts";

/* Pieces shared by the time-series charts and the scatter plots. */

const HEIGHT = 220;

/**
 * Axis domain and ticks on multiples of `step`, padded so no point sits on
 * the frame. Computed here rather than by Recharts because function domains
 * turn off its "nice" tick placement.
 */
export function niceScale(
  values: readonly (number | null)[],
  step: number,
): { domain: [number, number]; ticks: number[] } {
  const present = values.filter((v): v is number => v !== null);
  if (present.length === 0) return { domain: [0, step], ticks: [0, step] };
  const low = Math.floor((Math.min(...present) - step / 2) / step) * step;
  const high = Math.ceil((Math.max(...present) + step / 2) / step) * step;
  const ticks: number[] = [];
  for (let t = Math.max(0, low); t <= high; t += step) ticks.push(t);
  return { domain: [Math.max(0, low), high], ticks };
}

export const axisProps = {
  tick: { fill: "var(--text-muted)", fontSize: 12 },
  tickLine: false,
  axisLine: { stroke: "var(--axis)" },
} as const;

export function Frame({ children }: { children: ReactElement }) {
  return (
    <ResponsiveContainer
      width="100%"
      height={HEIGHT}
      initialDimension={{ width: 800, height: HEIGHT }}
    >
      {children}
    </ResponsiveContainer>
  );
}
