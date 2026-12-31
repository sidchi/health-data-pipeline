import { DataError } from "./data";
import {
  issuesInView,
  looksLikeQualityReport,
  parseQualityReport,
  type QualityIssue,
  qualityUrlFor,
} from "./quality";

const issue = (overrides: Partial<QualityIssue> = {}): QualityIssue => ({
  check: "plausible_range",
  severity: "warning",
  source: "whoop",
  day: "2026-01-10",
  message: "resting HR 120 bpm",
  value: 120,
  ...overrides,
});

describe("parseQualityReport", () => {
  it("accepts the report the pipeline publishes", () => {
    const published = { version: 1, ok: true, issues: [{ ...issue(), record: null }] };
    expect(parseQualityReport(published).issues).toEqual([issue()]);
  });

  it.each([
    [null, /not a quality report/],
    [{ version: 1 }, /not a quality report/],
    [{ version: 2, issues: [] }, /unsupported quality report version 2/],
    [{ version: 1, issues: [3] }, /issues\[0\] must be an object/],
    [{ version: 1, issues: [{ ...issue(), severity: "fatal" }] }, /severity/],
    [{ version: 1, issues: [{ ...issue(), message: 1 }] }, /must be strings/],
    [{ version: 1, issues: [{ ...issue(), day: "2026-13-40" }] }, /YYYY-MM-DD/],
  ])("rejects %j", (input, message) => {
    expect(() => parseQualityReport(input)).toThrow(DataError);
    expect(() => parseQualityReport(input)).toThrow(message);
  });

  it("is told apart from a daily view", () => {
    expect(looksLikeQualityReport({ version: 1, issues: [] })).toBe(true);
    expect(looksLikeQualityReport({ "2026-01-01": {} })).toBe(false);
  });
});

describe("issuesInView", () => {
  const view = (issues: QualityIssue[]) =>
    issuesInView({ issues }, "whoop", "2026-01-08", "2026-01-14");

  it("keeps only this source's issues inside the dates, errors first", () => {
    const inside = issue();
    const error = issue({ severity: "error", day: "2026-01-14" });
    const shown = view([
      inside,
      error,
      issue({ day: "2026-01-07" }),
      issue({ day: "2026-01-15" }),
      issue({ source: "oura" }),
    ]);
    expect(shown).toEqual([error, inside]);
  });

  it("counts a coverage gap that starts before the dates but runs into them", () => {
    const gap = issue({ check: "coverage_gap", day: "2026-01-06", value: 3 });
    expect(view([gap])).toEqual([gap]);
    expect(view([{ ...gap, value: 2 }])).toEqual([]);
  });

  it("always shows problems with the feed itself", () => {
    const stale = issue({ check: "stale_source", severity: "error", day: "2025-12-01" });
    expect(view([stale])).toEqual([stale]);
  });
});

describe("qualityUrlFor", () => {
  it.each([
    ["data/daily.json", "data/quality.json"],
    ["local/daily.json", "local/quality.json"],
    ["daily.json", "quality.json"],
    ["https://example.test/export.json", null],
    ["my-daily.json", null],
  ])("%s -> %s", (daily, expected) => {
    expect(qualityUrlFor(daily)).toBe(expected);
  });
});
