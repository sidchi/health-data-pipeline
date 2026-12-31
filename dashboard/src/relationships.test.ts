import { toSeries } from "./data";
import { lagPairs, type Pair, pearson } from "./relationships";

const series = toSeries(
  {
    "2026-01-01": { whoop: { sleep_time_asleep_s: 25200, strain: 14, readiness_score: 50 } },
    "2026-01-02": { whoop: { sleep_time_asleep_s: 28800, strain: 8, readiness_score: 30 } },
    // 2026-01-03 is missing entirely.
    "2026-01-04": { whoop: { strain: 10, readiness_score: 90 } },
  },
  "whoop",
);

describe("lagPairs", () => {
  it("pairs a night with the recovery of the same wake day at lag 0", () => {
    expect(lagPairs(series, "sleepHours", 0).map((p) => [p.day, p.x, p.recovery])).toEqual([
      ["2026-01-01", 7, 50],
      ["2026-01-02", 8, 30],
    ]);
  });

  it("counts lag in calendar days, so a missing day is not skipped over", () => {
    expect(lagPairs(series, "strain", 1)).toEqual([
      { day: "2026-01-01", recoveryDay: "2026-01-02", x: 14, recovery: 30 },
    ]);
    expect(lagPairs(series, "strain", 2)).toEqual([
      { day: "2026-01-02", recoveryDay: "2026-01-04", x: 8, recovery: 90 },
    ]);
  });

  it("never reaches outside the days it was given", () => {
    expect(lagPairs(series.slice(0, 1), "strain", 1)).toEqual([]);
  });
});

describe("pearson", () => {
  const pairs = (values: [number, number][]): Pair[] =>
    values.map(([x, recovery]) => ({ day: "d", recoveryDay: "d", x, recovery }));

  it("matches a hand-computed coefficient", () => {
    // dx = -1.5,-.5,.5,1.5; dy = -1,1,-1,1 -> 2 / sqrt(5 * 4)
    const r = pearson(
      pairs([
        [1, 1],
        [2, 3],
        [3, 1],
        [4, 3],
      ]),
      2,
    );
    expect(r).toBeCloseTo(2 / Math.sqrt(20), 12);
  });

  it("is -1 for a perfect inverse line", () => {
    expect(
      pearson(
        pairs([
          [0.1, 0.3],
          [0.2, 0.2],
          [0.3, 0.1],
        ]),
        2,
      ),
    ).toBeCloseTo(-1, 12);
  });

  it("is null with too few pairs or a constant side", () => {
    const six = pairs(Array.from({ length: 6 }, (_, i) => [i, i] as [number, number]));
    expect(pearson(six)).toBeNull();
    expect(pearson(pairs(Array.from({ length: 8 }, (_, i) => [5, i])))).toBeNull();
    expect(pearson([], 0)).toBeNull();
  });
});
