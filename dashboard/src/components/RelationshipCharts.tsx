import { useId, useState } from "react";
import { CartesianGrid, Scatter, ScatterChart, Tooltip, XAxis, YAxis } from "recharts";
import { type DayPoint, formatHours, shortDate } from "../data";
import {
  type Driver,
  type Lag,
  LAGS,
  lagPairs,
  MIN_PAIRS_FOR_R,
  type Pair,
  pearson,
} from "../relationships";
import { ChartCard } from "./ChartCard";
import { axisProps, Frame, niceScale } from "./chartKit";

interface Relationship {
  title: string;
  driver: Driver;
  /** Column and axis name of the x value. */
  label: string;
  defaultLag: Lag;
  format: (x: number) => string;
  lagLabels: Record<Lag, string>;
}

const SLEEP: Relationship = {
  title: "Sleep and recovery",
  driver: "sleepHours",
  label: "Asleep",
  defaultLag: 0,
  format: formatHours,
  lagLabels: {
    0: "that morning",
    1: "1 day later",
    2: "2 days later",
    3: "3 days later",
  },
};

const STRAIN: Relationship = {
  title: "Strain and recovery",
  driver: "strain",
  label: "Strain",
  defaultLag: 1,
  format: String,
  lagLabels: {
    0: "that morning (before the strain)",
    1: "next morning",
    2: "2 days later",
    3: "3 days later",
  },
};

function describeFit(pairs: Pair[]): string {
  const count = `${pairs.length} paired day${pairs.length === 1 ? "" : "s"}`;
  const r = pearson(pairs);
  if (r !== null) return `${count}, Pearson r = ${r.toFixed(2)}`;
  return pairs.length < MIN_PAIRS_FOR_R
    ? `${count}; r needs at least ${MIN_PAIRS_FOR_R}`
    : `${count}; r is undefined because one value never changes`;
}

function RelationshipChart({ spec, points }: { spec: Relationship; points: DayPoint[] }) {
  const [lag, setLag] = useState<Lag>(spec.defaultLag);
  const lagId = useId();
  const pairs = lagPairs(points, spec.driver, lag);
  const xScale = niceScale(
    pairs.map((p) => p.x),
    spec.driver === "strain" ? 4 : 1,
  );
  return (
    <ChartCard
      title={spec.title}
      description={`${spec.label} on one day against recovery ${spec.lagLabels[lag]}. An association in one person's data, not proof of cause.`}
      legend={
        <div className="chart-controls">
          <label htmlFor={lagId}>Recovery</label>
          <select id={lagId} value={lag} onChange={(e) => setLag(Number(e.target.value) as Lag)}>
            {LAGS.map((l) => (
              <option key={l} value={l}>
                {spec.lagLabels[l]}
              </option>
            ))}
          </select>
          <span className="muted" role="status">
            {describeFit(pairs)}
          </span>
        </div>
      }
      rows={pairs}
      columns={[
        { header: `${spec.label} day`, value: (p) => shortDate(p.day) },
        { header: spec.label, value: (p) => spec.format(p.x) },
        { header: "Recovery day", value: (p) => shortDate(p.recoveryDay) },
        { header: "Recovery", value: (p) => String(p.recovery) },
      ]}
    >
      <Frame>
        <ScatterChart margin={{ top: 8, right: 8, bottom: 0, left: -16 }}>
          <CartesianGrid stroke="var(--grid)" />
          <XAxis
            type="number"
            dataKey="x"
            name={spec.label}
            unit={spec.driver === "sleepHours" ? "h" : ""}
            {...xScale}
            {...axisProps}
          />
          <YAxis
            type="number"
            dataKey="recovery"
            name="Recovery"
            domain={[0, 100]}
            ticks={[0, 33, 66, 100]}
            {...axisProps}
          />
          <Tooltip
            cursor={{ stroke: "var(--axis)" }}
            content={({ active, payload }) => {
              const pair = payload?.[0]?.payload as Pair | undefined;
              if (!active || !pair) return null;
              return (
                <div className="tooltip">
                  <div>
                    {shortDate(pair.day)}: {spec.label.toLowerCase()} {spec.format(pair.x)}
                  </div>
                  <div>
                    {shortDate(pair.recoveryDay)}: recovery {pair.recovery}
                  </div>
                </div>
              );
            }}
          />
          <Scatter data={pairs} fill="var(--series-1)" isAnimationActive={false} />
        </ScatterChart>
      </Frame>
    </ChartCard>
  );
}

export function RelationshipCharts({ points }: { points: DayPoint[] }) {
  return (
    <>
      <RelationshipChart spec={SLEEP} points={points} />
      <RelationshipChart spec={STRAIN} points={points} />
    </>
  );
}
