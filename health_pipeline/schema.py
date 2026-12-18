"""The unified, source-agnostic health data model.

Every connector (WHOOP, Apple Health, Oura, ...) normalises its native records
into the four record types below. The model is deliberately small and makes a
few decisions explicit instead of leaving them to each consumer:

**Units.** Durations are whole seconds, energy is kilojoules, heart rate is
beats per minute, HRV is milliseconds, temperature is degrees Celsius,
distance is metres and percentages are 0-100 (never 0-1).

**Time.** Every instant is a timezone-aware :class:`~datetime.datetime` that
keeps the wearer's *local* UTC offset, so the local calendar day can always be
recovered without a separate timezone column. Records normalise their instants
to a *fixed* offset (:func:`as_fixed_offset`): a ``zoneinfo`` zone is resolved
to the offset in effect at that instant. Python compares and subtracts two
datetimes that share a ``tzinfo`` object by wall clock, ignoring the offset, so
a night that spans a DST change would otherwise get the wrong duration (or be
rejected as ending before it started). The start and end of one record may
carry different offsets — travel, or a sleep across a DST change — and all
arithmetic on them is on instants. ``docs/time.md`` has the full rules.

**Which day does a record belong to?** Sleep and the recovery measured during
it belong to the local date the wearer *woke up* (the night of Sunday into
Monday is Monday's sleep, and Monday's recovery). Activity belongs to the local
date it happened on. This differs from :func:`whoop_exporter.summary.build_daily_summary`,
which keys by the UTC start date for backward compatibility with existing
Drive exports.

**Incomparable numbers stay apart.** WHOOP and Oura report HRV as RMSSD;
Apple Watch reports SDNN. They are different statistics, so they get different
fields rather than one ``hrv`` column that silently mixes them. Likewise,
``readiness_score`` keeps each vendor's own 0-100 score and is only comparable
within one source; records are never blended across sources.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timezone
from enum import StrEnum
from typing import Any, ClassVar, Self

#: Version of the serialised document written by :meth:`HealthDataset.to_dict`.
#:
#: * **v1** — ``{"schema_version", "sources", "records"}``.
#: * **v2** — adds ``"units"`` (the unit of every numeric field) and ``"counts"``
#:   (records per kind), so a file explains itself and a truncated one is
#:   detectable. The records themselves are unchanged, which is why v1 files
#:   upgrade losslessly (:func:`upgrade_payload`).
SCHEMA_VERSION = 2
#: Versions :meth:`HealthDataset.from_dict` reads. Older ones are upgraded on the way in.
SUPPORTED_SCHEMA_VERSIONS = (1, 2)

KCAL_TO_KJ = 4.184


class Source(StrEnum):
    """Where a record came from."""

    WHOOP = "whoop"
    APPLE_HEALTH = "apple_health"
    OURA = "oura"


class Sport(StrEnum):
    """A small shared vocabulary of workout types.

    Vendors have hundreds of activity types; dashboards need a handful. Anything
    without a clear mapping becomes :attr:`OTHER`, and the vendor's own label is
    kept in :attr:`Workout.source_sport`.
    """

    RUNNING = "running"
    CYCLING = "cycling"
    WALKING = "walking"
    HIKING = "hiking"
    SWIMMING = "swimming"
    STRENGTH = "strength"
    HIIT = "hiit"
    YOGA = "yoga"
    ROWING = "rowing"
    OTHER = "other"


class SchemaError(ValueError):
    """A record violates an invariant of the unified model."""


_UNIT_SUFFIXES = {
    "_s": "s",
    "_kj": "kJ",
    "_bpm": "bpm",
    "_ms": "ms",
    "_c": "degC",
    "_pct": "%",
    "_m": "m",
}
_UNIT_NAMES = {
    "readiness_score": "score 0-100 (vendor scale)",
    "activity_score": "score 0-100 (vendor scale)",
    "strain": "WHOOP strain 0-21",
    "steps": "count",
    "respiratory_rate_bpm": "breaths/min",
}


def _require_aware(name: str, value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise SchemaError(f"{name} must be timezone-aware, got {value!r}")


def _require_range(name: str, value: float | None, low: float, high: float) -> None:
    if value is not None and not low <= value <= high:
        raise SchemaError(f"{name}={value!r} is outside [{low}, {high}]")


def _require_non_negative(obj: Any, *names: str) -> None:
    for name in names:
        value = getattr(obj, name)
        if value is not None and value < 0:
            raise SchemaError(f"{name} must be >= 0, got {value!r}")


def as_fixed_offset(value: datetime) -> datetime:
    """The same instant, with the UTC offset in effect at it frozen into a fixed tzinfo.

    Wall-clock fields are unchanged; ``fold`` is resolved into the offset and reset.
    Values that already carry a :class:`datetime.timezone` are returned as they are.
    """
    offset = value.utcoffset()
    if offset is None:
        raise SchemaError(f"expected a timezone-aware datetime, got {value!r}")
    if isinstance(value.tzinfo, timezone):
        return value
    return value.replace(tzinfo=timezone(offset), fold=0)


def _normalise_instants(obj: Any, *names: str) -> None:
    for name in names:
        value = getattr(obj, name)
        _require_aware(name, value)
        # Frozen dataclass: assignment in __post_init__ has to bypass __setattr__.
        object.__setattr__(obj, name, as_fixed_offset(value))


def wake_day(end: datetime) -> date:
    """The local calendar date a sleep (and its recovery) is attributed to.

    That is the date on the wearer's clock when they woke, using the UTC offset
    carried by ``end``. The offset at the *start* does not matter, so a red-eye
    flight or a DST change during the night cannot move the night to another day.
    """
    return end.date()


def field_units() -> dict[str, dict[str, str]]:
    """``{kind: {field: unit}}`` for every numeric field, derived from the dataclasses.

    Units follow the naming convention in the module docstring (``_s``, ``_kj``,
    ``_bpm``, ...); a numeric field that follows neither the suffix convention nor
    :data:`_UNIT_NAMES` raises, so adding a field forces a unit decision.
    """
    out: dict[str, dict[str, str]] = {}
    for cls in (SleepSession, DailyRecovery, DailyActivity, Workout):
        units: dict[str, str] = {}
        for f in fields(cls):
            annotation = str(f.type)
            if not any(t in annotation for t in ("int", "float")) or "bool" in annotation:
                continue
            unit = _UNIT_NAMES.get(f.name) or next(
                (u for suffix, u in _UNIT_SUFFIXES.items() if f.name.endswith(suffix)), None
            )
            if unit is None:
                raise SchemaError(f"{cls.kind}.{f.name} has no unit")
            units[f.name] = unit
        out[cls.kind] = units
    return out


def upgrade_payload(data: Mapping[str, Any]) -> dict[str, Any]:
    """A serialised dataset of any supported version, as the current version.

    v1 → v2 only adds the self-describing ``units`` and ``counts`` blocks;
    records are carried over untouched, so the upgrade is lossless and
    idempotent. Raises :class:`SchemaError` for an unknown version, or a v2
    document whose ``counts`` disagree with its records (a truncated file).
    """
    version = data.get("schema_version")
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        raise SchemaError(f"unsupported schema_version {version!r}")
    records = list(data.get("records", []))
    counts = dict(sorted(Counter(r.get("kind") for r in records).items()))
    if version == SCHEMA_VERSION and data.get("counts", counts) != counts:
        raise SchemaError(f"counts {data['counts']!r} do not match the records {counts!r}")
    return {
        "schema_version": SCHEMA_VERSION,
        "sources": sorted(data.get("sources", [])),
        "units": field_units(),
        "counts": counts,
        "records": records,
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class SleepSession:
    """One continuous sleep period (a night or a nap)."""

    kind: ClassVar[str] = "sleep"

    source: Source
    source_id: str
    start: datetime
    end: datetime
    is_nap: bool
    time_in_bed_s: int
    time_asleep_s: int | None = None
    light_s: int | None = None
    deep_s: int | None = None
    rem_s: int | None = None
    awake_s: int | None = None
    efficiency_pct: float | None = None
    respiratory_rate_bpm: float | None = None

    def __post_init__(self) -> None:
        _normalise_instants(self, "start", "end")
        if self.end <= self.start:
            raise SchemaError(f"sleep {self.source_id}: end {self.end} is not after {self.start}")
        _require_non_negative(
            self, "time_in_bed_s", "time_asleep_s", "light_s", "deep_s", "rem_s", "awake_s"
        )
        if self.time_asleep_s is not None and self.time_asleep_s > self.time_in_bed_s:
            raise SchemaError(f"sleep {self.source_id}: asleep longer than in bed")
        _require_range("efficiency_pct", self.efficiency_pct, 0, 100)

    @property
    def day(self) -> date:
        return wake_day(self.end)


@dataclass(frozen=True, slots=True, kw_only=True)
class DailyRecovery:
    """Overnight physiology and the vendor's readiness/recovery score for one day."""

    kind: ClassVar[str] = "recovery"

    source: Source
    day: date
    readiness_score: float | None = None
    resting_hr_bpm: float | None = None
    hrv_rmssd_ms: float | None = None
    hrv_sdnn_ms: float | None = None
    spo2_pct: float | None = None
    skin_temp_c: float | None = None
    skin_temp_deviation_c: float | None = None

    def __post_init__(self) -> None:
        _require_range("readiness_score", self.readiness_score, 0, 100)
        _require_range("spo2_pct", self.spo2_pct, 0, 100)
        _require_range("resting_hr_bpm", self.resting_hr_bpm, 20, 250)
        _require_non_negative(self, "hrv_rmssd_ms", "hrv_sdnn_ms")


@dataclass(frozen=True, slots=True, kw_only=True)
class DailyActivity:
    """Whole-day load and movement."""

    kind: ClassVar[str] = "activity"

    source: Source
    day: date
    strain: float | None = None
    activity_score: float | None = None
    steps: int | None = None
    active_energy_kj: float | None = None
    total_energy_kj: float | None = None
    average_hr_bpm: float | None = None
    max_hr_bpm: float | None = None

    def __post_init__(self) -> None:
        _require_range("strain", self.strain, 0, 21)
        _require_range("activity_score", self.activity_score, 0, 100)
        _require_non_negative(self, "steps", "active_energy_kj", "total_energy_kj")


@dataclass(frozen=True, slots=True, kw_only=True)
class Workout:
    """One recorded exercise session."""

    kind: ClassVar[str] = "workout"

    source: Source
    source_id: str
    start: datetime
    end: datetime
    sport: Sport
    source_sport: str | None = None
    energy_kj: float | None = None
    average_hr_bpm: float | None = None
    max_hr_bpm: float | None = None
    distance_m: float | None = None
    strain: float | None = None

    def __post_init__(self) -> None:
        _normalise_instants(self, "start", "end")
        if self.end < self.start:
            raise SchemaError(f"workout {self.source_id}: end {self.end} is before {self.start}")
        _require_non_negative(self, "energy_kj", "distance_m")
        _require_range("strain", self.strain, 0, 21)

    @property
    def day(self) -> date:
        """The local date the workout started on (its start's own offset)."""
        return self.start.date()

    @property
    def duration_s(self) -> int:
        """Elapsed seconds between the two instants, whatever their offsets."""
        return int((self.end - self.start).total_seconds())


UnifiedRecord = SleepSession | DailyRecovery | DailyActivity | Workout
RECORD_TYPES: tuple[type[UnifiedRecord], ...] = (
    SleepSession,
    DailyRecovery,
    DailyActivity,
    Workout,
)
_BY_KIND: dict[str, type[UnifiedRecord]] = {t.kind: t for t in RECORD_TYPES}


def _encode(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def record_to_dict(record: UnifiedRecord) -> dict[str, Any]:
    """JSON-safe dict, tagged with ``kind`` so a mixed list can be decoded."""
    return {"kind": record.kind, **{k: _encode(v) for k, v in asdict(record).items()}}


def record_from_dict(data: Mapping[str, Any]) -> UnifiedRecord:
    """Inverse of :func:`record_to_dict`. Raises :class:`SchemaError` on bad input."""
    kind = data.get("kind")
    cls = _BY_KIND.get(kind)  # type: ignore[arg-type]
    if cls is None:
        raise SchemaError(f"unknown record kind {kind!r}")
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        if f.name not in data:
            continue
        value = data[f.name]
        if value is not None:
            if f.name == "source":
                value = Source(value)
            elif f.name == "sport":
                value = Sport(value)
            elif f.name in ("start", "end"):
                value = datetime.fromisoformat(value)
            elif f.name == "day":
                value = date.fromisoformat(value)
        kwargs[f.name] = value
    try:
        return cls(**kwargs)
    except TypeError as exc:  # missing required field
        raise SchemaError(f"{kind}: {exc}") from exc


@dataclass(slots=True)
class HealthDataset:
    """A bag of unified records, possibly from several sources."""

    sleep: list[SleepSession] = field(default_factory=list)
    recovery: list[DailyRecovery] = field(default_factory=list)
    activity: list[DailyActivity] = field(default_factory=list)
    workouts: list[Workout] = field(default_factory=list)

    def __iter__(self) -> Iterator[UnifiedRecord]:
        yield from self.sleep
        yield from self.recovery
        yield from self.activity
        yield from self.workouts

    def __len__(self) -> int:
        return len(self.sleep) + len(self.recovery) + len(self.activity) + len(self.workouts)

    def add(self, record: UnifiedRecord) -> None:
        match record:
            case SleepSession():
                self.sleep.append(record)
            case DailyRecovery():
                self.recovery.append(record)
            case DailyActivity():
                self.activity.append(record)
            case Workout():
                self.workouts.append(record)

    @classmethod
    def of(cls, records: Iterable[UnifiedRecord]) -> Self:
        dataset = cls()
        for record in records:
            dataset.add(record)
        return dataset

    @classmethod
    def merge(cls, *datasets: HealthDataset) -> Self:
        return cls.of(r for d in datasets for r in d)

    @property
    def sources(self) -> set[Source]:
        return {r.source for r in self}

    def sorted(self) -> HealthDataset:
        """A copy with every list in a stable (source, time) order."""

        def by_time(r: SleepSession | Workout) -> tuple[str, datetime, str]:
            return (r.source.value, r.start, r.source_id)

        def by_day(r: DailyRecovery | DailyActivity) -> tuple[str, date]:
            return (r.source.value, r.day)

        return HealthDataset(
            sleep=sorted(self.sleep, key=by_time),
            recovery=sorted(self.recovery, key=by_day),
            activity=sorted(self.activity, key=by_day),
            workouts=sorted(self.workouts, key=by_time),
        )

    def daily(self) -> dict[str, dict[str, dict[str, Any]]]:
        """``{day: {source: metrics}}`` — one flat row per day per source.

        Sources are kept side by side rather than averaged: their scores are not
        on the same scale. Within a source, the longest non-nap sleep provides the
        night's metrics and naps are counted separately (the same rule as the
        WHOOP daily summary).

        The view depends only on the set of records, not on the order they were
        added in: a dataset read back from the DuckDB store (ordered by key)
        yields the same view as one loaded straight from the export.
        """
        ordered = self.sorted()
        out: dict[str, dict[str, dict[str, Any]]] = {}

        def row(day: date, source: Source) -> dict[str, Any]:
            return out.setdefault(day.isoformat(), {}).setdefault(source.value, {})

        skip = {"source", "day"}
        for rec in ordered.recovery:
            row(rec.day, rec.source).update(
                {k: v for k, v in asdict(rec).items() if k not in skip and v is not None}
            )
        for act in ordered.activity:
            row(act.day, act.source).update(
                {k: v for k, v in asdict(act).items() if k not in skip and v is not None}
            )

        grouped: dict[tuple[date, Source], list[SleepSession]] = {}
        for s in ordered.sleep:
            grouped.setdefault((s.day, s.source), []).append(s)
        for (day, source), sessions in grouped.items():
            target = row(day, source)
            naps = [s for s in sessions if s.is_nap]
            nights = [s for s in sessions if not s.is_nap]
            target["nap_count"] = len(naps)
            target["nap_time_asleep_s"] = sum(n.time_asleep_s or 0 for n in naps)
            if nights:
                night = max(nights, key=lambda s: s.time_in_bed_s)
                for name in ("time_in_bed_s", "time_asleep_s", "light_s", "deep_s", "rem_s",
                             "awake_s", "efficiency_pct", "respiratory_rate_bpm"):  # fmt: skip
                    if (value := getattr(night, name)) is not None:
                        target[f"sleep_{name}"] = value

        for w in ordered.workouts:
            row(w.day, w.source).setdefault("workouts", []).append(
                {"sport": w.sport.value, "duration_s": w.duration_s, "energy_kj": w.energy_kj}
            )

        return {day: out[day] for day in sorted(out)}

    def to_dict(self) -> dict[str, Any]:
        ordered = self.sorted()
        return upgrade_payload(
            {
                "schema_version": SCHEMA_VERSION,
                "sources": sorted(s.value for s in self.sources),
                "records": [record_to_dict(r) for r in ordered],
            }
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """Read a serialised dataset of any supported version (v1 is upgraded first)."""
        upgraded = upgrade_payload(data)
        return cls.of(record_from_dict(r) for r in upgraded["records"])
