"""Property tests for time handling: wake-day attribution, durations and round trips.

Hypothesis generates instants anywhere in 1971-2099, in every IANA zone (and
fixed offsets), with either ``fold``, so DST gaps and repeated hours, half-hour
and 45-minute offsets, and historical offsets with odd seconds all turn up. The
examples in ``test_timezones.py`` pin the same rules on named cases.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone
from functools import cache
from itertools import pairwise
from zoneinfo import ZoneInfo, available_timezones

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from health_pipeline.connectors.apple_health import parse_apple_date
from health_pipeline.connectors.base import parse_offset
from health_pipeline.connectors.whoop import WhoopConnector
from health_pipeline.schema import (
    HealthDataset,
    SleepSession,
    Source,
    Sport,
    Workout,
    as_fixed_offset,
    record_from_dict,
    record_to_dict,
)
from health_pipeline.store import HealthStore
from whoop_exporter.client import whoop_timestamp
from whoop_exporter.sample import format_offset

# Naive UTC instants, whole seconds: the resolution every source reports in.
utc_instants = st.datetimes(min_value=datetime(1971, 1, 1), max_value=datetime(2099, 12, 31)).map(
    lambda d: d.replace(microsecond=0, tzinfo=UTC)
)

# Real UTC offsets are whole minutes between -12:00 and +14:00 (in steps of 15
# minutes today; history had odder ones, which the IANA zones below cover).
offset_minutes = st.integers(min_value=-12 * 60, max_value=14 * 60)
fixed_offsets = offset_minutes.map(lambda m: timezone(timedelta(minutes=m)))
zones = st.one_of(st.timezones(), fixed_offsets)


def _offset(zone: ZoneInfo, instant: datetime) -> timedelta:
    return instant.astimezone(zone).utcoffset() or timedelta(0)


def _find_change(zone: ZoneInfo, low: datetime, high: datetime) -> datetime:
    """Bisect to the first second at which ``zone``'s offset differs from at ``low``."""
    before = _offset(zone, low)
    while high - low > timedelta(seconds=1):
        mid = (low + (high - low) / 2).replace(microsecond=0)
        if _offset(zone, mid) == before:
            low = mid
        else:
            high = mid
    return high


@cache
def _dst_transitions(key: str, year: int) -> tuple[datetime, ...]:
    """The (usually two) offset changes of zone ``key`` in ``year``, as UTC instants."""
    zone = ZoneInfo(key)
    probes = [datetime(year, 1, 15, tzinfo=UTC), datetime(year, 7, 15, tzinfo=UTC),
              datetime(year + 1, 1, 15, tzinfo=UTC)]  # fmt: skip
    return tuple(
        _find_change(zone, low, high)
        for low, high in pairwise(probes)
        if _offset(zone, low) != _offset(zone, high)
    )


# Zones observing DST in 2026: where the bugs this module guards against live.
DST_ZONES = sorted(
    key
    for key in available_timezones()
    if not key.startswith(("Etc/", "SystemV/")) and _dst_transitions(key, 2026)
)


@st.composite
def across_a_dst_change(draw: st.DrawFn, max_length: timedelta) -> tuple[datetime, datetime]:
    """A start and end on one ZoneInfo clock that straddle one of its DST changes."""
    zone = ZoneInfo(draw(st.sampled_from(DST_ZONES)))
    year = draw(st.integers(min_value=1990, max_value=2060))
    changes = _dst_transitions(zone.key, year) or _dst_transitions(zone.key, 2026)
    change = draw(st.sampled_from(changes))
    before = timedelta(seconds=draw(st.integers(1, int(max_length.total_seconds()) - 1)))
    after = timedelta(seconds=draw(st.integers(0, int((max_length - before).total_seconds()))))
    return (change - before).astimezone(zone), (change + after).astimezone(zone)


sleep_lengths = st.integers(min_value=60, max_value=16 * 3600).map(lambda s: timedelta(seconds=s))
workout_lengths = st.integers(min_value=0, max_value=6 * 3600).map(lambda s: timedelta(seconds=s))


@st.composite
def zoned(draw: st.DrawFn, instant: datetime) -> datetime:
    """``instant`` seen on a random zone's clock, with a random (meaningless) fold."""
    local = instant.astimezone(draw(zones))
    # astimezone sets fold correctly; flipping it on an unambiguous time is a no-op
    # by PEP 495, and on an ambiguous one names a different instant, so only keep
    # the flip if the instant is unchanged.
    flipped = local.replace(fold=1 - local.fold)
    return flipped if flipped.astimezone(UTC) == instant else local


@st.composite
def sleeps(draw: st.DrawFn, source_id: str = "s") -> SleepSession:
    start = draw(utc_instants)
    end = start + draw(sleep_lengths)
    return SleepSession(
        source=draw(st.sampled_from(Source)),
        source_id=source_id,
        start=draw(zoned(start)),
        end=draw(zoned(end)),
        is_nap=draw(st.booleans()),
        time_in_bed_s=int((end - start).total_seconds()),
    )


@st.composite
def workouts(draw: st.DrawFn, source_id: str = "w") -> Workout:
    start = draw(utc_instants)
    end = start + draw(workout_lengths)
    return Workout(
        source=draw(st.sampled_from(Source)),
        source_id=source_id,
        start=draw(zoned(start)),
        end=draw(zoned(end)),
        sport=draw(st.sampled_from(Sport)),
    )


def same_instant_and_offset(a: datetime, b: datetime) -> bool:
    return a.astimezone(UTC) == b.astimezone(UTC) and a.utcoffset() == b.utcoffset()


# ------------------------------------------------------------------ the schema


@given(instant=utc_instants, data=st.data())
def test_as_fixed_offset_keeps_instant_offset_and_wall_clock(instant, data) -> None:
    value = data.draw(zoned(instant))
    fixed = as_fixed_offset(value)
    assert isinstance(fixed.tzinfo, timezone)
    assert same_instant_and_offset(fixed, value)
    assert fixed.replace(tzinfo=None) == value.replace(tzinfo=None)
    assert as_fixed_offset(fixed) is fixed


@given(instant=utc_instants, length=sleep_lengths, data=st.data())
def test_sleep_duration_is_elapsed_time_whatever_the_zones(instant, length, data) -> None:
    start, end = data.draw(zoned(instant)), data.draw(zoned(instant + length))
    night = SleepSession(
        source=Source.WHOOP,
        source_id="s",
        start=start,
        end=end,
        is_nap=False,
        time_in_bed_s=int(length.total_seconds()),
    )
    assert night.end - night.start == length
    assert same_instant_and_offset(night.start, start)
    assert same_instant_and_offset(night.end, end)


@given(span=across_a_dst_change(max_length=timedelta(hours=16)))
def test_durations_across_a_dst_change_on_one_clock(span) -> None:
    # Both ends share one ZoneInfo object: the case where Python's wall-clock
    # arithmetic is wrong, and what a connector handed zone-aware times produces.
    start, end = span
    assert start.tzinfo is end.tzinfo
    # Two changes within hours of each other (rare, historical) could cancel out.
    assume(start.utcoffset() != end.utcoffset())
    elapsed = end.astimezone(UTC) - start.astimezone(UTC)
    night = SleepSession(
        source=Source.APPLE_HEALTH,
        source_id="s",
        start=start,
        end=end,
        is_nap=False,
        time_in_bed_s=int(elapsed.total_seconds()),
    )
    assert night.end - night.start == elapsed
    assert night.day == end.date()
    workout = Workout(source=Source.OURA, source_id="w", start=start, end=end, sport=Sport.OTHER)
    assert workout.duration_s == int(elapsed.total_seconds())


@given(workout=workouts())
def test_workout_duration_matches_utc_arithmetic(workout: Workout) -> None:
    elapsed = workout.end.astimezone(UTC) - workout.start.astimezone(UTC)
    assert workout.duration_s == int(elapsed.total_seconds())
    assert workout.duration_s >= 0


@given(night=sleeps())
def test_wake_day_is_the_local_date_at_waking(night: SleepSession) -> None:
    utc_end = night.end.astimezone(UTC)
    offset = night.end.utcoffset()
    assert offset is not None
    assert night.day == (utc_end + offset).date()


@given(night=sleeps(), other_start=st.data())
def test_wake_day_ignores_the_offset_at_the_start(night: SleepSession, other_start) -> None:
    # Travel during the night (or a DST change) must not move the night.
    start = other_start.draw(zoned(night.start.astimezone(UTC)))
    moved = SleepSession(
        source=night.source,
        source_id=night.source_id,
        start=start,
        end=night.end,
        is_nap=night.is_nap,
        time_in_bed_s=night.time_in_bed_s,
    )
    assert moved.day == night.day


@given(
    first=utc_instants,
    gap=st.integers(min_value=0, max_value=72 * 3600).map(lambda s: timedelta(seconds=s)),
    tz=fixed_offsets,
)
def test_wake_day_is_monotonic_at_a_fixed_offset(first, gap, tz) -> None:
    # Only at one fixed offset: an offset drop larger than the time since local
    # midnight (eastbound across the date line) gives a later wake-up an earlier date.
    assert (first + gap).astimezone(tz).date() >= first.astimezone(tz).date()


# -------------------------------------------------------------- serialisation


@given(record=st.one_of(sleeps(), workouts()))
def test_json_round_trip_keeps_instants_offsets_and_day(record) -> None:
    decoded = record_from_dict(json.loads(json.dumps(record_to_dict(record))))
    assert decoded == record
    assert same_instant_and_offset(decoded.start, record.start)
    assert same_instant_and_offset(decoded.end, record.end)
    assert decoded.day == record.day


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    night_list=st.lists(sleeps(), min_size=1, max_size=4),
    workout_list=st.lists(workouts(), min_size=0, max_size=3),
)
def test_duckdb_round_trip_keeps_instants_offsets_and_day(night_list, workout_list) -> None:
    # Unique ids so every generated record survives the upsert.
    records = [
        *(_with_id(s, f"s{i}") for i, s in enumerate(night_list)),
        *(_with_id(w, f"w{i}") for i, w in enumerate(workout_list)),
    ]
    with HealthStore() as store:
        store.load(records, label="property")
        back = {(r.source, r.source_id): r for r in store.read()}
        assert len(back) == len(records)
        for record in records:
            stored = back[(record.source, record.source_id)]
            assert stored == record
            assert same_instant_and_offset(stored.start, record.start)
            assert same_instant_and_offset(stored.end, record.end)
            assert stored.day == record.day
            # The materialised ``day`` column agrees with Python's attribution.
            one_day = store.read(sources=[record.source], start=record.day, end=record.day)
            assert record.source_id in {r.source_id for r in one_day}


def _with_id(record, source_id: str):
    data = record_to_dict(record)
    data["source_id"] = source_id
    return record_from_dict(data)


# ---------------------------------------------------------------- connectors


@given(minutes=offset_minutes)
def test_offset_labels_round_trip(minutes: int) -> None:
    label = format_offset(timedelta(minutes=minutes))
    assert parse_offset(label).utcoffset(None) == timedelta(minutes=minutes)
    assert parse_offset(label.replace(":", "")).utcoffset(None) == timedelta(minutes=minutes)


@given(start=utc_instants, length=sleep_lengths, minutes=offset_minutes, nap=st.booleans())
def test_whoop_sleep_attribution(start, length, minutes, nap) -> None:
    end = start + length
    offset = timedelta(minutes=minutes)
    raw = {
        "id": "s",
        "start": whoop_timestamp(start),
        "end": whoop_timestamp(end),
        "timezone_offset": format_offset(offset),
        "nap": nap,
        "score_state": "PENDING_SCORE",
    }
    (night,) = WhoopConnector().parse({"sleep": [raw]}).sleep
    assert night.start.astimezone(UTC) == start
    assert night.end.astimezone(UTC) == end
    assert night.start.utcoffset() == night.end.utcoffset() == offset
    assert night.time_in_bed_s == int(length.total_seconds())
    assert night.day == (end + offset).date()


@given(instant=utc_instants, minutes=offset_minutes)
def test_apple_health_dates_keep_their_offset(instant, minutes) -> None:
    local = instant.astimezone(timezone(timedelta(minutes=minutes)))
    parsed = parse_apple_date(local.strftime("%Y-%m-%d %H:%M:%S %z"))
    assert same_instant_and_offset(parsed, local)


@given(night_list=st.lists(sleeps(), min_size=1, max_size=6))
def test_daily_view_keys_are_wake_days(night_list) -> None:
    nights = [_with_id(s, f"s{i}") for i, s in enumerate(night_list)]
    view = HealthDataset.of(nights).daily()
    expected = {(n.day.isoformat(), n.source.value) for n in nights}
    actual = {(day, source) for day, by_source in view.items() for source in by_source}
    assert actual == expected
    assert all(isinstance(date.fromisoformat(day), date) for day in view)
