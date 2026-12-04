"""Data-quality checks over the unified model.

:mod:`health_pipeline.schema` rejects records that are *impossible* (a sleep
that ends before it starts, a 140 % SpO2). This module looks for data that is
*possible but suspicious*, or that is individually valid but wrong as a set,
and reports it instead of dropping it: the person looking at the dashboard
should decide whether a 3 a.m. resting heart rate of 115 is a sensor glitch or
a fever.

Every finding is an :class:`Issue` with a severity:

``error``
    The data will corrupt aggregates or the feed is broken: overlapping sleep
    sessions from one source (a night counted twice), an average heart rate
    above the maximum, a source that stopped delivering, records dated in the
    future. A scheduled run can fail on these (``--fail-on error``).
``warning``
    Unusual but plausible: a 15-hour sleep, a resting HR of 28, a few days with
    no data (the strap was charging). Worth a look, never worth blocking on.

The checks are pure functions of a :class:`~health_pipeline.schema.HealthDataset`
plus :class:`QualityOptions`, so the report is deterministic: re-running the
pipeline on the same store produces byte-identical output. Nothing reads the
clock; freshness is only checked when the caller passes ``as_of``.

Thresholds are deliberately wide. They are meant to catch unit mix-ups
(kcal stored as kJ, a 0-1 score stored as 0-100), duplicated imports and dead
feeds, not to second-guess physiology. They are configurable through
:class:`QualityOptions` and the plausibility table :data:`PLAUSIBLE_RANGES`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum
from itertools import pairwise
from typing import Any

from ..schema import (
    DailyActivity,
    DailyRecovery,
    HealthDataset,
    SleepSession,
    Source,
    UnifiedRecord,
    Workout,
)

QUALITY_REPORT_VERSION = 1
DEFAULT_MAX_STALENESS_DAYS = 3


class Severity(StrEnum):
    """How much an issue matters; see the module docstring."""

    WARNING = "warning"
    ERROR = "error"


class FailOn(StrEnum):
    """Which severities make :meth:`QualityReport.fails` true."""

    ERROR = "error"
    WARNING = "warning"
    NEVER = "never"


@dataclass(frozen=True, slots=True, order=True)
class Issue:
    """One finding. Ordered by (source, day, check, record) for stable reports."""

    source: str
    day: date
    check: str
    record: str | None
    severity: Severity = field(compare=False)
    message: str = field(compare=False)
    value: float | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "severity": self.severity.value,
            "source": self.source,
            "day": self.day.isoformat(),
            "record": self.record,
            "message": self.message,
            "value": self.value,
        }


@dataclass(frozen=True, slots=True)
class PlausibleRange:
    """A field whose values outside ``[low, high]`` are suspicious (a warning)."""

    record_type: type[UnifiedRecord]
    field: str
    low: float
    high: float
    unit: str


#: Wide plausibility bands. Values outside them are possible (an elite athlete's
#: resting HR of 28) but far more often mean a unit mix-up or a sensor fault.
PLAUSIBLE_RANGES: tuple[PlausibleRange, ...] = (
    PlausibleRange(DailyRecovery, "resting_hr_bpm", 30, 110, "bpm"),
    PlausibleRange(DailyRecovery, "hrv_rmssd_ms", 5, 250, "ms"),
    PlausibleRange(DailyRecovery, "hrv_sdnn_ms", 5, 250, "ms"),
    PlausibleRange(DailyRecovery, "spo2_pct", 85, 100, "%"),
    PlausibleRange(DailyRecovery, "skin_temp_c", 28, 40, "°C"),
    PlausibleRange(DailyRecovery, "skin_temp_deviation_c", -3, 3, "°C"),
    PlausibleRange(SleepSession, "respiratory_rate_bpm", 6, 30, "breaths/min"),
    PlausibleRange(DailyActivity, "average_hr_bpm", 30, 200, "bpm"),
    PlausibleRange(DailyActivity, "max_hr_bpm", 40, 230, "bpm"),
    PlausibleRange(DailyActivity, "steps", 0, 100_000, "steps"),
    PlausibleRange(DailyActivity, "total_energy_kj", 0, 40_000, "kJ"),
    PlausibleRange(Workout, "average_hr_bpm", 40, 220, "bpm"),
    PlausibleRange(Workout, "max_hr_bpm", 50, 230, "bpm"),
)


@dataclass(frozen=True, slots=True)
class QualityOptions:
    """Thresholds for the checks. The defaults suit a single wearer's daily data."""

    #: Check freshness and future-dated records against this day. ``None``
    #: (the default) skips both, which keeps reports on historical or sample
    #: data reproducible.
    as_of: date | None = None
    #: A source whose latest day is more than this many days before ``as_of``
    #: is stale (an error: the feed is broken).
    max_staleness_days: int = DEFAULT_MAX_STALENESS_DAYS
    #: Overlap between two sleeps of one source that is tolerated (clock jitter
    #: at the boundary of a sleep and a nap).
    sleep_overlap_tolerance: timedelta = timedelta(minutes=5)
    min_night: timedelta = timedelta(hours=2)
    max_night: timedelta = timedelta(hours=14)
    max_nap: timedelta = timedelta(hours=4)
    max_workout: timedelta = timedelta(hours=12)
    #: Stage totals may differ from time asleep by this much (or 2 %, whichever
    #: is larger) before it is flagged; vendors round each stage separately.
    stage_tolerance: timedelta = timedelta(minutes=5)
    ranges: tuple[PlausibleRange, ...] = PLAUSIBLE_RANGES

    def __post_init__(self) -> None:
        if self.max_staleness_days < 0:
            raise ValueError("max_staleness_days must be >= 0")
        if self.min_night >= self.max_night:
            raise ValueError("min_night must be shorter than max_night")


# ------------------------------------------------------------------ helpers


def _ref(record: UnifiedRecord) -> str:
    """A short, stable identifier for the record an issue is about."""
    match record:
        case SleepSession() | Workout():
            return f"{record.kind} {record.source.value}:{record.source_id}"
        case _:
            return f"{record.kind} {record.source.value} {record.day.isoformat()}"


def _issue(
    record: UnifiedRecord,
    check: str,
    severity: Severity,
    message: str,
    value: float | None = None,
) -> Issue:
    return Issue(
        source=record.source.value,
        day=record.day,
        check=check,
        record=_ref(record),
        severity=severity,
        message=message,
        value=value,
    )


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h"


# ------------------------------------------------------------------ checks

Check = Callable[[HealthDataset, QualityOptions], Iterable[Issue]]


def check_plausible_ranges(dataset: HealthDataset, options: QualityOptions) -> Iterable[Issue]:
    """Values outside the wide bands in :attr:`QualityOptions.ranges`."""
    by_type: dict[type, list[PlausibleRange]] = {}
    for rule in options.ranges:
        by_type.setdefault(rule.record_type, []).append(rule)
    for record in dataset:
        for rule in by_type.get(type(record), ()):
            value = getattr(record, rule.field)
            if value is not None and not rule.low <= value <= rule.high:
                yield _issue(
                    record,
                    "implausible_value",
                    Severity.WARNING,
                    f"{rule.field}={value:g} {rule.unit} is outside the plausible range "
                    f"{rule.low:g}..{rule.high:g}",
                    float(value),
                )


def check_heart_rate_order(dataset: HealthDataset, _options: QualityOptions) -> Iterable[Issue]:
    """An average heart rate above the maximum means swapped or mis-mapped fields."""
    for record in [*dataset.activity, *dataset.workouts]:
        avg, peak = record.average_hr_bpm, record.max_hr_bpm
        if avg is not None and peak is not None and avg > peak:
            yield _issue(
                record,
                "heart_rate_order",
                Severity.ERROR,
                f"average_hr_bpm={avg:g} is above max_hr_bpm={peak:g}",
                float(avg),
            )


def check_sleep_overlap(dataset: HealthDataset, options: QualityOptions) -> Iterable[Issue]:
    """Two sleeps of one source that overlap: the same night imported twice under new ids.

    Sessions are swept in start order against the latest end seen so far, so
    a long sleep that swallows several short ones is caught for each of them.
    """
    by_source: dict[Source, list[SleepSession]] = {}
    for s in dataset.sleep:
        by_source.setdefault(s.source, []).append(s)
    for sessions in by_source.values():
        sessions.sort(key=lambda s: (s.start, s.end, s.source_id))
        latest = sessions[0]
        for current in sessions[1:]:
            overlap = min(latest.end, current.end) - current.start
            if overlap > options.sleep_overlap_tolerance:
                yield _issue(
                    current,
                    "sleep_overlap",
                    Severity.ERROR,
                    f"overlaps {_ref(latest)} by {overlap.total_seconds() / 60:.0f} min; "
                    "the night may be counted twice",
                    overlap.total_seconds(),
                )
            if current.end > latest.end:
                latest = current


def check_sleep_duration(dataset: HealthDataset, options: QualityOptions) -> Iterable[Issue]:
    """Nights that are very short or very long, and naps longer than a night's worth."""
    for s in dataset.sleep:
        in_bed = timedelta(seconds=s.time_in_bed_s)
        if s.is_nap:
            if in_bed > options.max_nap:
                yield _issue(
                    s,
                    "sleep_duration",
                    Severity.WARNING,
                    f"nap of {_hours(s.time_in_bed_s)} is longer than "
                    f"{_hours(options.max_nap.total_seconds())}; is it a mislabelled night?",
                    float(s.time_in_bed_s),
                )
        elif not options.min_night <= in_bed <= options.max_night:
            yield _issue(
                s,
                "sleep_duration",
                Severity.WARNING,
                f"night of {_hours(s.time_in_bed_s)} in bed is outside "
                f"{_hours(options.min_night.total_seconds())}.."
                f"{_hours(options.max_night.total_seconds())}",
                float(s.time_in_bed_s),
            )


def check_sleep_stages(dataset: HealthDataset, options: QualityOptions) -> Iterable[Issue]:
    """Stage totals that disagree with the session's own time asleep / in bed."""
    tol = options.stage_tolerance.total_seconds()
    for s in dataset.sleep:
        stages = (s.light_s, s.deep_s, s.rem_s)
        if any(v is None for v in stages):
            continue
        asleep_from_stages = sum(v for v in stages if v is not None)
        if s.time_asleep_s is not None:
            diff = abs(asleep_from_stages - s.time_asleep_s)
            if diff > max(tol, 0.02 * s.time_asleep_s):
                yield _issue(
                    s,
                    "sleep_stages",
                    Severity.WARNING,
                    f"light+deep+rem={asleep_from_stages} s but time_asleep_s="
                    f"{s.time_asleep_s} s (off by {diff / 60:.0f} min)",
                    float(diff),
                )
        total = asleep_from_stages + (s.awake_s or 0)
        if total > s.time_in_bed_s + max(tol, 0.02 * s.time_in_bed_s):
            yield _issue(
                s,
                "sleep_stages",
                Severity.WARNING,
                f"stages add up to {_hours(total)}, more than {_hours(s.time_in_bed_s)} in bed",
                float(total - s.time_in_bed_s),
            )


def check_workout_duration(dataset: HealthDataset, options: QualityOptions) -> Iterable[Issue]:
    """Zero-length workouts (a tap on start/stop) and ones left running for hours."""
    for w in dataset.workouts:
        if w.duration_s == 0:
            yield _issue(w, "workout_duration", Severity.WARNING, "workout has zero duration", 0.0)
        elif w.duration_s > options.max_workout.total_seconds():
            yield _issue(
                w,
                "workout_duration",
                Severity.WARNING,
                f"workout lasted {_hours(w.duration_s)}; was it left running?",
                float(w.duration_s),
            )


def _days_by_source(dataset: HealthDataset) -> dict[Source, set[date]]:
    days: dict[Source, set[date]] = {}
    for record in dataset:
        days.setdefault(record.source, set()).add(record.day)
    return days


def check_coverage_gaps(dataset: HealthDataset, _options: QualityOptions) -> Iterable[Issue]:
    """Runs of days with no record at all from a source, inside that source's own span.

    One issue per gap rather than per day, so a week off the wrist is one line.
    """
    for source, days in _days_by_source(dataset).items():
        ordered = sorted(days)
        for prev, nxt in pairwise(ordered):
            missing = (nxt - prev).days - 1
            if missing > 0:
                first, last = prev + timedelta(days=1), nxt - timedelta(days=1)
                span = first.isoformat() if missing == 1 else f"{first} to {last}"
                yield Issue(
                    source=source.value,
                    day=first,
                    check="coverage_gap",
                    record=None,
                    severity=Severity.WARNING,
                    message=f"no data for {missing} day{'s' if missing > 1 else ''} ({span})",
                    value=float(missing),
                )


def check_freshness(dataset: HealthDataset, options: QualityOptions) -> Iterable[Issue]:
    """With ``as_of``: sources that stopped delivering, and records dated in the future.

    A record one day ahead is allowed: the wearer may be east of the machine
    running the check.
    """
    if options.as_of is None:
        return
    for source, days in _days_by_source(dataset).items():
        latest = max(days)
        lag = (options.as_of - latest).days
        if lag > options.max_staleness_days:
            yield Issue(
                source=source.value,
                day=latest,
                check="stale_source",
                record=None,
                severity=Severity.ERROR,
                message=f"latest data is from {latest}, {lag} days before {options.as_of} "
                f"(limit {options.max_staleness_days})",
                value=float(lag),
            )
    horizon = options.as_of + timedelta(days=1)
    for record in dataset:
        if record.day > horizon:
            yield _issue(
                record,
                "future_record",
                Severity.ERROR,
                f"dated {record.day}, after {options.as_of}; check the timezone handling",
            )


#: Every check, in report order. Add new checks here.
CHECKS: tuple[Check, ...] = (
    check_plausible_ranges,
    check_heart_rate_order,
    check_sleep_overlap,
    check_sleep_duration,
    check_sleep_stages,
    check_workout_duration,
    check_coverage_gaps,
    check_freshness,
)


# ------------------------------------------------------------------ report


@dataclass(frozen=True, slots=True)
class SourceCoverage:
    """How much data one source contributed."""

    records: int
    first_day: date
    last_day: date
    days_with_data: int

    @property
    def span_days(self) -> int:
        return (self.last_day - self.first_day).days + 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "records": self.records,
            "first_day": self.first_day.isoformat(),
            "last_day": self.last_day.isoformat(),
            "days_with_data": self.days_with_data,
            "span_days": self.span_days,
        }


@dataclass(frozen=True, slots=True)
class QualityReport:
    """The outcome of :func:`check_dataset`."""

    issues: tuple[Issue, ...]
    coverage: dict[str, SourceCoverage]
    as_of: date | None = None

    @property
    def errors(self) -> tuple[Issue, ...]:
        return tuple(i for i in self.issues if i.severity is Severity.ERROR)

    @property
    def warnings(self) -> tuple[Issue, ...]:
        return tuple(i for i in self.issues if i.severity is Severity.WARNING)

    @property
    def ok(self) -> bool:
        """No errors (warnings are allowed)."""
        return not self.errors

    def fails(self, fail_on: FailOn | str = FailOn.ERROR) -> bool:
        match FailOn(fail_on):
            case FailOn.ERROR:
                return bool(self.errors)
            case FailOn.WARNING:
                return bool(self.issues)
            case FailOn.NEVER:
                return False

    def by_check(self) -> dict[str, int]:
        return dict(sorted(Counter(i.check for i in self.issues).items()))

    def summary(self) -> str:
        e, w = len(self.errors), len(self.warnings)
        return f"{e} error{'s' * (e != 1)}, {w} warning{'s' * (w != 1)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": QUALITY_REPORT_VERSION,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "ok": self.ok,
            "counts": {
                "error": len(self.errors),
                "warning": len(self.warnings),
                "by_check": self.by_check(),
            },
            "sources": {s: c.to_dict() for s, c in sorted(self.coverage.items())},
            "issues": [i.to_dict() for i in self.issues],
        }

    def to_markdown(self, *, max_issues: int = 200) -> str:
        """A human-readable report; long issue lists are truncated with a count."""
        status = "OK" if self.ok else "FAILED"
        lines = [f"# Data quality: {status} ({self.summary()})", ""]
        if self.as_of:
            lines += [f"Checked as of {self.as_of}.", ""]
        if self.coverage:
            lines += [
                "| Source | Records | First day | Last day | Days with data |",
                "|---|---:|---|---|---:|",
            ]
            for name, c in sorted(self.coverage.items()):
                lines.append(
                    f"| {name} | {c.records} | {c.first_day} | {c.last_day} | "
                    f"{c.days_with_data}/{c.span_days} |"
                )
            lines.append("")
        else:
            lines += ["No records.", ""]
        if not self.issues:
            lines.append("No issues found.")
            return "\n".join(lines) + "\n"
        lines += [
            "| Severity | Check | Source | Day | Record | Detail |",
            "|---|---|---|---|---|---|",
        ]
        for issue in self.issues[:max_issues]:
            lines.append(
                f"| {issue.severity.value} | {issue.check} | {issue.source} | "
                f"{issue.day} | {issue.record or ''} | {issue.message} |"
            )
        if len(self.issues) > max_issues:
            lines += ["", f"…and {len(self.issues) - max_issues} more (see the JSON report)."]
        return "\n".join(lines) + "\n"


def _coverage(dataset: HealthDataset) -> dict[str, SourceCoverage]:
    records = Counter(r.source for r in dataset)
    return {
        source.value: SourceCoverage(
            records=records[source],
            first_day=min(days),
            last_day=max(days),
            days_with_data=len(days),
        )
        for source, days in _days_by_source(dataset).items()
    }


def check_dataset(
    dataset: HealthDataset,
    options: QualityOptions | None = None,
    *,
    checks: Sequence[Check] = CHECKS,
) -> QualityReport:
    """Run ``checks`` over ``dataset``. Errors sort before warnings, then by source and day."""
    options = options or QualityOptions()
    issues = [issue for check in checks for issue in check(dataset, options)]
    issues.sort(key=lambda i: (i.severity is not Severity.ERROR, i))
    return QualityReport(issues=tuple(issues), coverage=_coverage(dataset), as_of=options.as_of)
