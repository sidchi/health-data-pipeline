"""Cross-source reconciliation: a "best available" daily view with per-field provenance.

The unified daily view (:meth:`HealthDataset.daily`) keeps sources side by side:
on a night tracked by both a WHOOP strap and an Oura ring there are two resting
heart rates, two sleep durations and so on. That is the right thing to store,
but a chart wants one number per day. This module picks it, says where every
number came from, and flags the days where the sources disagree by more than
their usual measurement noise, which usually means one device was loose,
charging, or worn by someone else.

Three rules shape the result:

**Pick, never blend.** Every value in the best view is a value one source
actually reported, chosen by a configurable source priority, and the
``provenance`` map names that source. Averaging WHOOP and Oura would produce a
number neither device measured and hide which one was wrong.

**Some fields must come from the same source.** Time in bed, time asleep,
the sleep stages and sleep efficiency all describe one hypnogram. Taking deep
sleep from Oura and REM from WHOOP would give stages that no longer add up, so
these fields form a *group* (:data:`GROUPS`): the group's anchor field decides
the source and every other member comes from that source or is left out.

**Not every number can be compared, or even picked.** Each metric has a
:class:`MetricKind` in :data:`METRICS`:

``comparable``
    The same physical quantity measured the same way (resting HR, RMSSD,
    SpO2, sleep duration, steps). Picked by priority *and* cross-checked
    against a :class:`Tolerance`.
``source_specific``
    The same quantity, but vendor algorithms differ so much that a gap is
    expected rather than suspicious (sleep stage minutes, energy estimates,
    skin temperature from a wrist vs. a finger). Picked, never cross-checked.
``vendor_scale``
    A vendor's own score (WHOOP recovery and strain, Oura readiness and
    activity). Picking one per day would chart a series that silently switches
    scale whenever the preferred device is missing, so these are left out of
    the best view entirely and stay in the per-source daily view.

Metrics the table does not know (a field added to the schema later) are
treated as ``source_specific``: picked, with provenance, never compared.
Workouts are left out; matching the same run recorded by two devices is an
event-matching problem, not a per-day field choice.

Like the quality checks, everything here is a pure function of the dataset
and :class:`ReconcileOptions`: the same store always yields byte-identical
output.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..schema import HealthDataset, Source

RECONCILE_REPORT_VERSION = 1

#: The default order sources are tried in. WHOOP first because it is the
#: primary feed of this project; any order is valid.
DEFAULT_PRIORITY: tuple[Source, ...] = (Source.WHOOP, Source.OURA, Source.APPLE_HEALTH)

#: Daily-view keys that are not per-day scalar metrics.
EXCLUDED_FIELDS: frozenset[str] = frozenset({"workouts"})


class MetricKind(StrEnum):
    """How a metric is treated across sources; see the module docstring."""

    COMPARABLE = "comparable"
    SOURCE_SPECIFIC = "source_specific"
    VENDOR_SCALE = "vendor_scale"


@dataclass(frozen=True, slots=True)
class Tolerance:
    """How far apart two sources may be before a day is flagged.

    Values agree when their spread (max - min) is at most
    ``max(absolute, relative * largest magnitude)``: an absolute floor for
    small values and a relative band for large ones (10 % of 12 000 steps is
    a lot more than 10 % of 3 000).
    """

    absolute: float = 0.0
    relative: float = 0.0

    def __post_init__(self) -> None:
        if self.absolute < 0 or self.relative < 0:
            raise ValueError(f"tolerance must be non-negative, got {self}")

    def allowed(self, values: Sequence[float]) -> float:
        return max(self.absolute, self.relative * max(abs(v) for v in values))

    def to_dict(self) -> dict[str, float]:
        return {"absolute": self.absolute, "relative": self.relative}


@dataclass(frozen=True, slots=True)
class MetricPolicy:
    """What kind of metric this is, its tolerance if comparable, and its display unit."""

    kind: MetricKind
    tolerance: Tolerance | None = None
    unit: str = ""

    def __post_init__(self) -> None:
        if (self.kind is MetricKind.COMPARABLE) != (self.tolerance is not None):
            raise ValueError("exactly the comparable metrics have a tolerance")


def _cmp(unit: str, absolute: float = 0.0, relative: float = 0.0) -> MetricPolicy:
    return MetricPolicy(MetricKind.COMPARABLE, Tolerance(absolute, relative), unit)


def _specific(unit: str) -> MetricPolicy:
    return MetricPolicy(MetricKind.SOURCE_SPECIFIC, unit=unit)


_VENDOR = MetricPolicy(MetricKind.VENDOR_SCALE)
_MINUTES = 60

#: Every metric of the daily view. Tolerances are deliberately loose: they are
#: meant to catch a device that was off the wrist half the night, not the few
#: beats per minute two good sensors normally differ by.
METRICS: Mapping[str, MetricPolicy] = {
    # Recovery
    "readiness_score": _VENDOR,
    "resting_hr_bpm": _cmp("bpm", absolute=5),
    "hrv_rmssd_ms": _cmp("ms", absolute=10, relative=0.25),
    "hrv_sdnn_ms": _specific("ms"),  # only Apple Watch reports SDNN
    "spo2_pct": _cmp("%", absolute=2),
    "skin_temp_c": _specific("°C"),  # wrist vs. finger: different absolute baselines
    "skin_temp_deviation_c": _specific("°C"),  # deviation from each vendor's own baseline
    # Activity
    "strain": _VENDOR,
    "activity_score": _VENDOR,
    "steps": _cmp("steps", absolute=1000, relative=0.15),
    "active_energy_kj": _specific("kJ"),  # vendors disagree on what counts as "active"
    "total_energy_kj": _cmp("kJ", relative=0.25),
    "average_hr_bpm": _specific("bpm"),  # depends on how long each device was worn
    "max_hr_bpm": _cmp("bpm", absolute=10),
    # Sleep (the main night; see GROUPS)
    "sleep_time_in_bed_s": _cmp("s", absolute=45 * _MINUTES),
    "sleep_time_asleep_s": _cmp("s", absolute=45 * _MINUTES),
    "sleep_light_s": _specific("s"),
    "sleep_deep_s": _specific("s"),
    "sleep_rem_s": _specific("s"),
    "sleep_awake_s": _specific("s"),
    "sleep_efficiency_pct": _cmp("%", absolute=10),
    "sleep_respiratory_rate_bpm": _cmp("br/min", absolute=2),
    "nap_count": _specific(""),
    "nap_time_asleep_s": _specific("s"),
}

#: Metrics that must come from one source. The first member is the anchor: the
#: group's source is the first one, in priority order, that reported it.
GROUPS: Mapping[str, tuple[str, ...]] = {
    "sleep": (
        "sleep_time_in_bed_s",
        "sleep_time_asleep_s",
        "sleep_light_s",
        "sleep_deep_s",
        "sleep_rem_s",
        "sleep_awake_s",
        "sleep_efficiency_pct",
    ),
    "naps": ("nap_count", "nap_time_asleep_s"),
}
_GROUP_OF: dict[str, str] = {m: g for g, members in GROUPS.items() for m in members}

#: Per-metric (or per-group) source orders that differ from the global one.
#: A phone plus watch counts steps better than a ring, and WHOOP counts none.
DEFAULT_PREFERENCES: Mapping[str, tuple[Source, ...]] = {
    "steps": (Source.APPLE_HEALTH, Source.OURA),
    "active_energy_kj": (Source.APPLE_HEALTH, Source.OURA),
}


def selection_unit(metric: str) -> str:
    """The name a source order is configured under: the metric's group, or the metric."""
    return _GROUP_OF.get(metric, metric)


def selection_units() -> list[str]:
    """Every name :attr:`ReconcileOptions.preferences` accepts."""
    singles = (
        m
        for m, p in METRICS.items()
        if m not in _GROUP_OF and p.kind is not MetricKind.VENDOR_SCALE
    )
    return sorted({*GROUPS, *singles})


def policy_for(metric: str) -> MetricPolicy:
    return METRICS.get(metric, MetricPolicy(MetricKind.SOURCE_SPECIFIC))


def _check_order(name: str, order: Sequence[Source]) -> None:
    if not order:
        raise ValueError(f"{name}: a source order needs at least one source")
    if len(set(order)) != len(order):
        raise ValueError(f"{name}: duplicate source in {[s.value for s in order]}")


@dataclass(frozen=True, slots=True)
class ReconcileOptions:
    """Source priorities and tolerance overrides.

    ``priority`` is the global order. ``preferences`` overrides it for one
    metric or group (see :func:`selection_units`); keys not given keep
    :data:`DEFAULT_PREFERENCES`. An order never has to list every source:
    sources it leaves out are tried afterwards, in the global order, so an
    incomplete list never drops data. ``tolerances`` replaces the tolerance of
    a comparable metric.
    """

    priority: tuple[Source, ...] = DEFAULT_PRIORITY
    preferences: Mapping[str, tuple[Source, ...]] = field(
        default_factory=lambda: dict(DEFAULT_PREFERENCES)
    )
    tolerances: Mapping[str, Tolerance] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_order("priority", self.priority)
        known = set(selection_units())
        for name, order in self.preferences.items():
            if name not in known:
                raise ValueError(
                    f"unknown metric or group {name!r} (choose from {', '.join(sorted(known))})"
                )
            _check_order(name, order)
        for name in self.tolerances:
            if policy_for(name).kind is not MetricKind.COMPARABLE:
                raise ValueError(f"{name!r} is not a comparable metric; it has no tolerance")

    @classmethod
    def with_preferences(
        cls,
        priority: Sequence[Source] = DEFAULT_PRIORITY,
        preferences: Mapping[str, Sequence[Source]] | None = None,
        tolerances: Mapping[str, Tolerance] | None = None,
    ) -> ReconcileOptions:
        """Options whose ``preferences`` extend the defaults instead of replacing them."""
        merged = {**DEFAULT_PREFERENCES, **{k: tuple(v) for k, v in (preferences or {}).items()}}
        return cls(tuple(priority), merged, dict(tolerances or {}))

    def order_for(self, unit: str) -> tuple[Source, ...]:
        preferred = tuple(self.preferences.get(unit, ()))
        rest = tuple(s for s in (*self.priority, *Source) if s not in preferred)
        return preferred + tuple(dict.fromkeys(rest))

    def tolerance_for(self, metric: str) -> Tolerance | None:
        return self.tolerances.get(metric, policy_for(metric).tolerance)

    def to_dict(self) -> dict[str, Any]:
        comparable = (m for m, p in METRICS.items() if p.kind is MetricKind.COMPARABLE)
        return {
            "priority": [s.value for s in self.priority],
            "preferences": {k: [s.value for s in v] for k, v in sorted(self.preferences.items())},
            "groups": {g: list(members) for g, members in GROUPS.items()},
            "tolerances": {m: self.tolerance_for(m).to_dict() for m in sorted(comparable)},  # type: ignore[union-attr]
            "excluded": sorted(
                [m for m, p in METRICS.items() if p.kind is MetricKind.VENDOR_SCALE]
                + list(EXCLUDED_FIELDS)
            ),
        }


@dataclass(frozen=True, slots=True)
class Disagreement:
    """One comparable metric on one day whose sources are further apart than allowed."""

    day: str
    metric: str
    values: Mapping[str, float]  # source -> reported value
    chosen: str | None  # the source the best view used for this metric
    spread: float
    allowed: float

    @property
    def ratio(self) -> float:
        """How many tolerances apart the sources are (> 1 by construction)."""
        return self.spread / self.allowed if self.allowed else math.inf

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "metric": self.metric,
            "values": dict(sorted(self.values.items())),
            "chosen": self.chosen,
            "spread": round(self.spread, 3),
            "allowed": round(self.allowed, 3),
        }


@dataclass(frozen=True, slots=True)
class DayView:
    """The best available values for one day and the source of each."""

    sources: tuple[str, ...]
    values: Mapping[str, Any]
    provenance: Mapping[str, str]
    flags: tuple[str, ...] = ()  # comparable metrics whose sources disagree

    def to_dict(self) -> dict[str, Any]:
        return {
            "sources": list(self.sources),
            "values": dict(sorted(self.values.items())),
            "provenance": dict(sorted(self.provenance.items())),
            "flags": list(self.flags),
        }


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """The best daily view, its provenance, and every cross-source disagreement."""

    days: Mapping[str, DayView]
    disagreements: Sequence[Disagreement]
    options: ReconcileOptions

    @property
    def multi_source_days(self) -> int:
        return sum(1 for v in self.days.values() if len(v.sources) > 1)

    @property
    def flagged_days(self) -> list[str]:
        return sorted({d.day for d in self.disagreements})

    def best_daily(self) -> dict[str, dict[str, Any]]:
        """``{day: {metric: value}}``, the shape a chart wants."""
        return {day: dict(view.values) for day, view in self.days.items()}

    def provenance_counts(self) -> dict[str, dict[str, int]]:
        """``{metric: {source: days}}``: how often each source supplied each metric."""
        counts: dict[str, Counter[str]] = {}
        for view in self.days.values():
            for metric, source in view.provenance.items():
                counts.setdefault(metric, Counter())[source] += 1
        return {m: dict(sorted(c.items())) for m, c in sorted(counts.items())}

    def summary(self) -> str:
        return (
            f"{len(self.days)} days, {self.multi_source_days} with several sources, "
            f"{len(self.disagreements)} disagreements on {len(self.flagged_days)} days"
        )

    def to_dict(self) -> dict[str, Any]:
        by_metric = Counter(d.metric for d in self.disagreements)
        return {
            "reconcile_version": RECONCILE_REPORT_VERSION,
            "policy": self.options.to_dict(),
            "summary": {
                "days": len(self.days),
                "multi_source_days": self.multi_source_days,
                "flagged_days": len(self.flagged_days),
                "disagreements": len(self.disagreements),
                "by_metric": dict(sorted(by_metric.items())),
            },
            "provenance": self.provenance_counts(),
            "days": {day: view.to_dict() for day, view in self.days.items()},
            "disagreements": [d.to_dict() for d in self.disagreements],
        }

    def to_markdown(self) -> str:
        lines = ["# Cross-source reconciliation", "", self.summary() + ".", ""]
        lines += [
            "Source priority: " + " > ".join(s.value for s in self.options.priority) + ".",
            "",
        ]
        if self.disagreements:
            lines += [
                "## Disagreements",
                "",
                "| Day | Metric | Values | Used | Spread | Allowed |",
                "|---|---|---|---|---|---|",
            ]
            for d in self.disagreements:
                values = ", ".join(
                    f"{s} {format_value(d.metric, v)}" for s, v in sorted(d.values.items())
                )
                lines.append(
                    f"| {d.day} | `{d.metric}` | {values} | {d.chosen or '-'} | "
                    f"{format_value(d.metric, d.spread)} | {format_value(d.metric, d.allowed)} |"
                )
            lines.append("")
        else:
            lines += ["No disagreements beyond tolerance.", ""]
        provenance = self.provenance_counts()
        if provenance:
            lines += ["## Provenance", "", "| Metric | Days per source |", "|---|---|"]
            for metric, counts in provenance.items():
                per = ", ".join(f"{s} {n}" for s, n in counts.items())
                lines.append(f"| `{metric}` | {per} |")
            lines.append("")
        return "\n".join(lines)


def format_value(metric: str, value: float) -> str:
    """Human-readable value with its unit (durations as hours and minutes)."""
    unit = policy_for(metric).unit
    if unit == "s":
        minutes = round(value / 60)
        return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"
    text = f"{value:,.0f}" if unit in ("steps", "kJ") else f"{value:g}"
    return f"{text} {unit}".rstrip()


def _numeric(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _reconcile_day(
    day: str, rows: Mapping[str, Mapping[str, Any]], options: ReconcileOptions
) -> tuple[DayView, list[Disagreement]]:
    metrics = {
        m
        for row in rows.values()
        for m, v in row.items()
        if m not in EXCLUDED_FIELDS
        and v is not None
        and policy_for(m).kind is not MetricKind.VENDOR_SCALE
    }

    values: dict[str, Any] = {}
    provenance: dict[str, str] = {}
    for unit in sorted({selection_unit(m) for m in metrics}):
        members = GROUPS.get(unit, (unit,))
        present = [m for m in members if m in metrics]
        # A group's source is the first that reported its anchor; failing that
        # (a row with only part of a group), the first that reported any member.
        anchor = members[0] if members[0] in metrics else present[0]
        for source in options.order_for(unit):
            row = rows.get(source.value)
            if row is not None and row.get(anchor) is not None:
                break
        else:  # pragma: no cover - `metrics` guarantees some row has the anchor
            continue
        for metric in present:
            if row.get(metric) is not None:
                values[metric] = row[metric]
                provenance[metric] = source.value

    disagreements: list[Disagreement] = []
    for metric in sorted(metrics):
        tolerance = options.tolerance_for(metric)
        if tolerance is None:
            continue
        reported = {
            s: float(row[metric])
            for s, row in rows.items()
            if _numeric(row.get(metric))  # None and non-numbers are not comparable
        }
        if len(reported) < 2:
            continue
        spread = max(reported.values()) - min(reported.values())
        allowed = tolerance.allowed(list(reported.values()))
        if spread > allowed and not math.isclose(spread, allowed, abs_tol=1e-9):
            disagreements.append(
                Disagreement(day, metric, reported, provenance.get(metric), spread, allowed)
            )

    view = DayView(
        sources=tuple(sorted(rows)),
        values=values,
        provenance=provenance,
        flags=tuple(d.metric for d in disagreements),
    )
    return view, disagreements


def reconcile_daily(
    daily: Mapping[str, Mapping[str, Mapping[str, Any]]],
    options: ReconcileOptions | None = None,
) -> Reconciliation:
    """Reconcile a ``{day: {source: metrics}}`` view (the shape of :meth:`HealthDataset.daily`)."""
    options = options or ReconcileOptions()
    days: dict[str, DayView] = {}
    disagreements: list[Disagreement] = []
    for day in sorted(daily):
        view, found = _reconcile_day(day, daily[day], options)
        days[day] = view
        disagreements.extend(found)
    return Reconciliation(days=days, disagreements=disagreements, options=options)


def reconcile(dataset: HealthDataset, options: ReconcileOptions | None = None) -> Reconciliation:
    """Reconcile every source in ``dataset`` into one best daily view."""
    return reconcile_daily(dataset.daily(), options)
