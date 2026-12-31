import { toSeries } from "./data";
import { editRange, selectRange } from "./dateRange";

const series = toSeries({ "2026-01-01": { whoop: {} }, "2026-01-05": { whoop: {} } }, "whoop");
const days = (points: typeof series) => points.map((p) => p.day);

describe("selectRange", () => {
  it("keeps the trailing n calendar days of a preset", () => {
    expect(days(selectRange(series, { kind: "last", days: 2 }))).toEqual([
      "2026-01-04",
      "2026-01-05",
    ]);
    expect(selectRange(series, { kind: "last", days: null })).toHaveLength(5);
    expect(selectRange(series, { kind: "last", days: 30 })).toHaveLength(5);
  });

  it("includes both ends of a custom range", () => {
    const picked = selectRange(series, { kind: "between", from: "2026-01-02", to: "2026-01-03" });
    expect(days(picked)).toEqual(["2026-01-02", "2026-01-03"]);
  });

  it("selects nothing when a custom range misses the series", () => {
    expect(selectRange(series, { kind: "between", from: "2026-02-01", to: "2026-02-02" })).toEqual(
      [],
    );
  });
});

describe("editRange", () => {
  const current = { from: "2026-01-02", to: "2026-01-04" };

  it("changes one end", () => {
    expect(editRange(current, "to", "2026-01-05")).toEqual({
      kind: "between",
      from: "2026-01-02",
      to: "2026-01-05",
    });
  });

  it("drags the other end along instead of inverting the range", () => {
    expect(editRange(current, "from", "2026-01-05")).toEqual({
      kind: "between",
      from: "2026-01-05",
      to: "2026-01-05",
    });
  });
});
