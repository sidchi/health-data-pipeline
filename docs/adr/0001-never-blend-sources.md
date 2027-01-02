# ADR 0001: Keep sources apart and never blend their values

## Status

Accepted. Recorded on 2027-01-02, after the code was written.

## Context

One wearer can have a WHOOP strap, an Oura ring and an Apple Watch reporting the same night. The
numbers look alike and often are not:

* WHOOP and Oura report HRV as RMSSD, Apple Watch reports SDNN. These are different statistics.
* WHOOP recovery and Oura readiness are both scored 0-100, from different proprietary formulas.
* Sleep stage minutes come from different algorithms, so their stages do not add up across devices.

A chart still wants one number per day.

## Decision

Store every source side by side, and when one value is needed **pick** it; never average.

* The schema has separate `hrv_rmssd_ms` and `hrv_sdnn_ms` fields, and records carry their `source`.
* Baselines and weekly summaries are computed per source.
* `health_pipeline/reconcile/core.py` builds a best-available view from a configurable source
  priority and records the chosen source for every field in `provenance`.
* Fields that describe one hypnogram (time in bed, time asleep, stages, efficiency) are a group and
  come from a single source.
* Vendor scores (recovery, readiness, strain, activity score) are left out of that view.
* Where two sources report a comparable metric and differ by more than a tolerance, the day is
  flagged and every reported value is kept.

The rule is about blending **across vendors**. Inside one Apple Health export the connector does
aggregate: it averages a day's samples and takes the largest per-device step and energy total,
because iPhone and Watch count the same movement twice.

## Consequences

* Every number shown was reported by a named source, and a disagreement stays visible.
* A wearer with two devices sees two series, not one.
* The best-available series can switch source from one day to the next, which may look like a step
  in the trend. `provenance` is what explains it.
* Each new metric needs an explicit policy (comparable, source-specific or vendor scale).

## Alternatives considered

* **Average the sources.** Produces a number no device measured and hides which one was wrong.
* **Calibrate one vendor onto another's scale.** Needs a long overlap for the same wearer, and the
  mapping would silently drift when a vendor changes its algorithm.
* **Support one primary device only.** Simple, but loses data on nights the strap was charging.

## Enforced by

* `tests/test_unified_schema.py::TestDataset::test_daily_keeps_sources_side_by_side`
* `tests/test_insights.py::test_sources_are_summarised_separately`
* `tests/test_reconcile.py::test_picks_by_priority_and_records_provenance`
* `tests/test_reconcile.py::test_a_group_comes_from_one_source_even_when_it_has_gaps`
* `tests/test_reconcile.py::test_vendor_scores_and_workouts_stay_out_of_the_best_view`
* `tests/test_connectors.py::TestAppleHealth::test_daily_totals_take_the_best_source_not_the_sum`
