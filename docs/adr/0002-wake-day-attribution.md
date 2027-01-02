# ADR 0002: Date a night by the local day the wearer woke

## Status

Accepted. Recorded on 2027-01-02, after the code was written.

## Context

A night usually spans two calendar dates, and the wearer's clock moves with DST and travel. Charts,
baselines and the join between a sleep and its recovery all need one date per record. The first
version of the exporter keyed days by the UTC start date, which can file a night under the day
before the one the wearer woke on.

## Decision

* A sleep, and the recovery computed from it, belong to the local date at `end`, using the UTC
  offset in effect at that instant (`wake_day` in `health_pipeline/schema.py`).
* A workout belongs to the local date it started on. A WHOOP cycle (day strain) belongs to the local
  date of its midpoint, because it runs from one sleep to the next.
* Daily documents a vendor has already dated (Oura readiness, activity, SpO2) keep that date. Apple
  Health daily values take each sample's local start date.
* Instants keep a fixed UTC offset, not a zone name. DuckDB stores UTC plus an offset column.

[docs/time.md](../time.md) has the full rules, including DST and the date line.

## Consequences

* The offset at bedtime cannot move a night to another day.
* A WHOOP recovery is dated from its sleep. If that sleep is missing from the export, the connector
  falls back to the cycle's date, then to a timestamp on the recovery.
* Crossing the date line eastbound repeats a local date. Both sleeps are kept, but a
  `(source, day)` row holds only one recovery.
* The legacy `summary` block in the Drive export still keys by UTC start date, so files written
  before this model stay comparable. The two views can disagree by a day.
* Without zone names the data cannot predict a future offset. Nothing needs it to.

## Alternatives considered

* **UTC date.** No offsets to carry, but wrong for much of the world, and it changes with travel.
* **Local date at bedtime.** Going to bed just before or after midnight would move the date.
* **Noon-to-noon windows.** Handles bedtimes around midnight, but dates a night by the evening it
  began, and shift workers sleeping across noon would be split.

## Enforced by

* `tests/test_unified_schema.py::TestInvariants::test_sleep_belongs_to_the_local_wake_date`
* `tests/test_connectors.py::TestWhoop::test_recovery_lands_on_the_wake_date_of_its_sleep`
* `tests/test_time_properties.py::test_wake_day_ignores_the_offset_at_the_start`
* `tests/test_time_properties.py::test_duckdb_round_trip_keeps_instants_offsets_and_day`
* `tests/test_timezones.py::TestTravel::test_red_eye_is_dated_by_the_arrival_clock`
* `tests/test_timezones.py::TestTravel::test_crossing_the_date_line_eastbound_repeats_a_day`
