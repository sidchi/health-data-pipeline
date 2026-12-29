/**
 * Reading `quality.json`, the report `python -m health_pipeline.run` publishes
 * next to `daily.json` (see `QualityReport.to_dict` in the Python package).
 */

import { DataError } from "./data";

export const QUALITY_REPORT_VERSION = 1;

export type Severity = "error" | "warning";

export interface QualityIssue {
  check: string;
  severity: Severity;
  source: string;
  day: string;
  message: string;
  /** Meaning depends on `check`; for `coverage_gap` it is the number of missing days. */
  value: number | null;
}

export interface QualityReport {
  issues: QualityIssue[];
}

const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;
const MS_PER_DAY = 86_400_000;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Whether parsed JSON claims to be a quality report rather than a daily view. */
export function looksLikeQualityReport(json: unknown): boolean {
  return isRecord(json) && "version" in json && "issues" in json;
}

function parseIssue(value: unknown, where: string): QualityIssue {
  if (!isRecord(value)) throw new DataError(`${where} must be an object`);
  const { check, severity, source, day, message } = value;
  if (severity !== "error" && severity !== "warning") {
    throw new DataError(`${where}.severity must be "error" or "warning"`);
  }
  if (typeof check !== "string" || typeof source !== "string" || typeof message !== "string") {
    throw new DataError(`${where}: check, source and message must be strings`);
  }
  if (typeof day !== "string" || !ISO_DAY.test(day) || Number.isNaN(Date.parse(day))) {
    throw new DataError(`${where}.day must be a YYYY-MM-DD date`);
  }
  return {
    check,
    severity,
    source,
    day,
    message,
    value: typeof value.value === "number" ? value.value : null,
  };
}

/** Validate untrusted JSON. A report of another version is refused, not guessed at. */
export function parseQualityReport(json: unknown): QualityReport {
  if (!isRecord(json) || !Array.isArray(json.issues)) {
    throw new DataError("not a quality report");
  }
  if (json.version !== QUALITY_REPORT_VERSION) {
    throw new DataError(`unsupported quality report version ${JSON.stringify(json.version)}`);
  }
  return { issues: json.issues.map((issue, i) => parseIssue(issue, `issues[${i}]`)) };
}

/** Problems with the feed itself, shown whatever dates are selected. */
const FEED_CHECKS = new Set(["stale_source", "future_record"]);

function lastAffectedDay(issue: QualityIssue): string {
  if (issue.check !== "coverage_gap" || issue.value === null || issue.value < 1) return issue.day;
  // A gap is filed under its first missing day but lasts `value` days.
  const end = Date.parse(`${issue.day}T00:00:00Z`) + (issue.value - 1) * MS_PER_DAY;
  return new Date(end).toISOString().slice(0, 10);
}

/** The issues of one source that touch the selected days, errors first. */
export function issuesInView(
  report: QualityReport,
  source: string,
  from: string,
  to: string,
): QualityIssue[] {
  return report.issues
    .filter(
      (i) =>
        i.source === source &&
        (FEED_CHECKS.has(i.check) || (i.day <= to && lastAffectedDay(i) >= from)),
    )
    .sort((a, b) => a.severity.localeCompare(b.severity) || a.day.localeCompare(b.day));
}

/**
 * Where the report for a daily view lives: beside it. Null when the URL is not a
 * `daily.json`, so a report is never attached to data it might not describe.
 */
export function qualityUrlFor(dailyUrl: string): string | null {
  return /(^|\/)daily\.json$/.test(dailyUrl)
    ? dailyUrl.replace(/daily\.json$/, "quality.json")
    : null;
}
