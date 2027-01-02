# ADR 0004: Report suspicious data instead of dropping it

## Status

Accepted. Recorded on 2027-01-02, after the code was written.

## Context

Wearable data is noisy. A resting heart rate of 115 can be a loose strap or a fever. A pipeline that
discards outliers decides for the wearer, and throws away exactly the days that matter most.

## Decision

Treat data in three tiers:

1. **Unreadable input** (wrong file type, broken JSON or XML) fails the load.
2. **Impossible or malformed records** (a sleep that ends before it starts, SpO2 of 140 %) are
   rejected by the schema; the connector logs and skips that one record and loads the rest.
3. **Possible but suspicious data** is kept unchanged and reported by
   `health_pipeline/quality/checks.py` as a `warning` or an `error`.

`python -m health_pipeline.run` publishes the report and never fails because of it. A scheduled job
that wants a gate runs `python -m health_pipeline.quality`, which exits 1 according to `--fail-on`.
Checks do not read the clock: freshness is tested only when `--as-of` is given.

## Consequences

* The dashboard keeps updating when one night looks odd, and shows why it is odd.
* Suspicious values reach the charts and the weekly means. Anomaly baselines use median and MAD, so
  one bad reading barely moves what later days are compared with.
* **Known gap:** records skipped in tier 2 are only logged. `quality.json` does not count them, so a
  reader of the dashboard cannot tell that a night was rejected.
* An `error` is advice, not enforcement, unless a job is wired to the gate.

## Alternatives considered

* **Drop or clip outliers.** Cleaner charts, but erases illness signals and hides unit mix-ups.
* **Fail the whole load on any bad record.** One corrupt night would block a year of history.
* **Quarantine suspicious records.** Needs a review step that a personal pipeline has nobody to run.

## Enforced by

* `tests/test_connectors.py::TestWhoop::test_malformed_record_is_skipped_and_logged`
* `tests/test_connectors.py::TestAppleHealth::test_rejects_bad_input`
* `tests/test_run.py::test_run_reports_but_does_not_fail_on_issues`
* `tests/test_quality.py::test_fail_on`
* `tests/test_quality.py::test_freshness_is_only_checked_with_as_of`
* `tests/test_quality.py::test_report_is_deterministic_regardless_of_input_order`
