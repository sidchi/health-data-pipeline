import { shortDate } from "../data";
import type { QualityIssue } from "../quality";

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/**
 * Data-quality status of what is on screen. `issues` is null when there is no
 * report, which is deliberately different from a clean one.
 */
export function QualityBadges({ issues }: { issues: QualityIssue[] | null }) {
  if (issues === null) {
    return (
      <section className="quality" aria-label="Data quality">
        <span className="badge">No quality report for this data</span>
      </section>
    );
  }
  const errors = issues.filter((i) => i.severity === "error").length;
  const warnings = issues.length - errors;
  return (
    <section className="quality" aria-label="Data quality">
      {issues.length === 0 && (
        <span className="badge badge-ok">✓ No quality issues in this view</span>
      )}
      {errors > 0 && <span className="badge badge-error">✕ {plural(errors, "error")}</span>}
      {warnings > 0 && <span className="badge badge-warning">! {plural(warnings, "warning")}</span>}
      {issues.length > 0 && (
        <details>
          <summary>What was flagged</summary>
          <ul>
            {issues.map((issue, n) => (
              <li key={n}>
                <strong>{issue.severity === "error" ? "Error" : "Warning"}</strong> ·{" "}
                {shortDate(issue.day)} · {issue.message}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}
