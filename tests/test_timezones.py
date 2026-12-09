"""Time zones, DST and travel: worked examples of the rules in ``docs/time.md``.

Every case is a hand-picked, synthetic night or workout at a real DST
transition or across a big change of offset. ``test_time_properties.py``
checks the same rules on generated inputs.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from health_pipeline.connectors.whoop import WhoopConnector
from health_pipeline.schema import (
    HealthDataset,
    SchemaError,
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
from whoop_exporter.sample import Athlete, format_offset, generate

NEW_YORK = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")
LORD_HOWE = ZoneInfo("Australia/Lord_Howe")  # DST shifts by 30 minutes, not an hour
HOUR = 3600


def sleep(start: datetime, end: datetime, source_id: str = "s", **extra) -> SleepSession:
    in_bed = int((end.astimezone(UTC) - start.astimezone(UTC)).total_seconds())
    return SleepSession(
        source=Source.WHOOP,
        source_id=source_id,
        start=start,
        end=end,
        is_nap=extra.pop("is_nap", False),
        time_in_bed_s=extra.pop("time_in_bed_s", in_bed),
        **extra,
    )


def whoop_sleep(sleep_id: str, start: datetime, end: datetime, offset: str) -> dict:
    """A WHOOP API sleep record: UTC instants plus one ``timezone_offset``."""
    return {
        "id": sleep_id,
        "start": whoop_timestamp(start),
        "end": whoop_timestamp(end),
        "timezone_offset": offset,
        "nap": False,
        "score_state": "PENDING_SCORE",  # timing only, so time in bed comes from the instants
    }


# --------------------------------------------------------------- zoneinfo input


class TestZoneInfoInstants:
    """Python subtracts and compares datetimes sharing a tzinfo object by wall
    clock. The schema freezes offsets so ZoneInfo input is safe."""

    def test_wall_clock_arithmetic_is_the_trap(self) -> None:
        start = datetime(2026, 10, 31, 23, 0, tzinfo=NEW_YORK)  # EDT, -04:00
        end = datetime(2026, 11, 1, 6, 0, tzinfo=NEW_YORK)  # EST, -05:00
        assert end - start == timedelta(hours=7)  # what naive Python says
        assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=8)

    def test_fall_back_night_has_its_real_duration(self) -> None:
        start = datetime(2026, 10, 31, 23, 0, tzinfo=NEW_YORK)
        end = datetime(2026, 11, 1, 6, 0, tzinfo=NEW_YORK)
        night = sleep(start, end)
        assert night.end - night.start == timedelta(hours=8)
        assert night.time_in_bed_s == 8 * HOUR
        assert night.start.utcoffset() == timedelta(hours=-4)
        assert night.end.utcoffset() == timedelta(hours=-5)
        assert night.day == date(2026, 11, 1)

    def test_spring_forward_night_has_its_real_duration(self) -> None:
        start = datetime(2026, 3, 28, 23, 0, tzinfo=LONDON)  # GMT
        end = datetime(2026, 3, 29, 7, 0, tzinfo=LONDON)  # BST
        night = sleep(start, end)
        assert night.time_in_bed_s == 7 * HOUR
        assert night.day == date(2026, 3, 29)

    def test_repeated_hour_is_ordered_by_instant_not_wall_clock(self) -> None:
        # 01:30 EDT, then 50 minutes later 01:20 EST: the clock went backwards.
        start = datetime(2026, 11, 1, 1, 30, tzinfo=NEW_YORK, fold=0)
        end = datetime(2026, 11, 1, 1, 20, tzinfo=NEW_YORK, fold=1)
        assert end < start  # same tzinfo object, so Python compares wall clocks
        workout = Workout(
            source=Source.WHOOP,
            source_id="w",
            start=start,
            end=end,
            sport=Sport.RUNNING,
        )
        assert workout.duration_s == 50 * 60
        assert workout.end.fold == 0  # resolved into the fixed offset
        assert workout.end.utcoffset() == timedelta(hours=-5)

    def test_an_end_really_before_the_start_is_still_rejected(self) -> None:
        start = datetime(2026, 11, 1, 1, 20, tzinfo=NEW_YORK, fold=1)  # EST, the later one
        end = datetime(2026, 11, 1, 1, 30, tzinfo=NEW_YORK, fold=0)  # EDT, 50 min earlier
        with pytest.raises(SchemaError, match="not after"):
            sleep(start, end, time_in_bed_s=600)

    def test_half_hour_dst_shift(self) -> None:
        # Lord Howe Island moves from +10:30 to +11:00 at 02:00 on 2026-10-04.
        start = datetime(2026, 10, 3, 22, 0, tzinfo=LORD_HOWE)
        end = datetime(2026, 10, 4, 6, 0, tzinfo=LORD_HOWE)
        night = sleep(start, end)
        assert night.time_in_bed_s == 7 * HOUR + 30 * 60
        assert night.start.utcoffset() == timedelta(hours=10, minutes=30)
        assert night.end.utcoffset() == timedelta(hours=11)

    def test_as_fixed_offset_keeps_instant_and_wall_clock(self) -> None:
        value = datetime(2026, 11, 1, 1, 30, tzinfo=NEW_YORK, fold=1)
        fixed = as_fixed_offset(value)
        # Not ``fixed == value``: PEP 495 makes inter-zone equality with a fold=1
        # time always False, which is one more reason to freeze offsets.
        assert fixed.astimezone(UTC) == value.astimezone(UTC)
        assert fixed.replace(tzinfo=None) == value.replace(tzinfo=None)
        assert isinstance(fixed.tzinfo, timezone)
        assert as_fixed_offset(fixed) is fixed

    def test_as_fixed_offset_rejects_naive(self) -> None:
        with pytest.raises(SchemaError, match="timezone-aware"):
            as_fixed_offset(datetime(2026, 1, 1, 6, 0))


# ------------------------------------------------------------------------ travel


class TestTravel:
    def test_each_night_is_dated_on_the_clock_where_the_wearer_woke(self) -> None:
        # London, then a flight to New York; WHOOP reports each sleep's local offset.
        export = {
            "sleep": [
                whoop_sleep(
                    "london",
                    datetime(2026, 6, 9, 21, 30, tzinfo=UTC),
                    datetime(2026, 6, 10, 5, 30, tzinfo=UTC),
                    "+01:00",
                ),
                whoop_sleep(
                    "new-york",
                    datetime(2026, 6, 11, 2, 0, tzinfo=UTC),  # 22:00 EDT on the 10th
                    datetime(2026, 6, 11, 10, 0, tzinfo=UTC),  # 06:00 EDT on the 11th
                    "-04:00",
                ),
            ]
        }
        sleeps = {s.source_id: s for s in WhoopConnector().parse(export).sleep}
        assert sleeps["london"].day == date(2026, 6, 10)
        assert sleeps["london"].end.hour == 6
        assert sleeps["new-york"].day == date(2026, 6, 11)
        assert sleeps["new-york"].end.hour == 6
        assert sleeps["new-york"].time_in_bed_s == 8 * HOUR

    def test_red_eye_is_dated_by_the_arrival_clock(self) -> None:
        # Fell asleep over New York (-04:00), woke on landing in London (+01:00).
        start = datetime(2026, 6, 10, 22, 0, tzinfo=timezone(timedelta(hours=-4)))
        end = datetime(2026, 6, 11, 8, 0, tzinfo=timezone(timedelta(hours=1)))
        night = sleep(start, end)
        assert night.time_in_bed_s == 5 * HOUR
        assert night.day == date(2026, 6, 11)

    def test_crossing_the_date_line_eastbound_repeats_a_day(self) -> None:
        # Auckland (+12:00) to Honolulu (-10:00) in the austral winter: both
        # nights wake on local 2026-07-10. Both are kept; the daily view shows
        # the longer one and the other stays in the dataset (and in the store).
        auckland = timezone(timedelta(hours=12))
        honolulu = timezone(timedelta(hours=-10))
        first = sleep(
            datetime(2026, 7, 9, 22, 0, tzinfo=auckland),
            datetime(2026, 7, 10, 6, 0, tzinfo=auckland),
            "auckland",
        )
        second = sleep(
            datetime(2026, 7, 9, 23, 0, tzinfo=honolulu),
            datetime(2026, 7, 10, 6, 0, tzinfo=honolulu),
            "honolulu",
        )
        assert first.end < second.end
        assert first.day == second.day == date(2026, 7, 10)
        dataset = HealthDataset.of([first, second])
        day = dataset.daily()["2026-07-10"]["whoop"]
        assert day["sleep_time_in_bed_s"] == 8 * HOUR
        with HealthStore() as store:
            store.load(dataset, label="date line")
            assert store.counts()["sleep_sessions"] == 2

    def test_crossing_the_date_line_westbound_skips_a_day(self) -> None:
        honolulu = timezone(timedelta(hours=-10))
        auckland = timezone(timedelta(hours=12))
        first = sleep(
            datetime(2026, 7, 9, 22, 0, tzinfo=honolulu),
            datetime(2026, 7, 10, 6, 0, tzinfo=honolulu),
        )
        second = sleep(
            datetime(2026, 7, 11, 22, 0, tzinfo=auckland),
            datetime(2026, 7, 12, 6, 0, tzinfo=auckland),
        )
        # One night later (26 h of real time), yet local 2026-07-11 never had a night.
        assert second.end - first.end == timedelta(hours=26)
        assert (first.day, second.day) == (date(2026, 7, 10), date(2026, 7, 12))

    def test_offsets_survive_json_and_duckdb(self) -> None:
        start = datetime(2026, 6, 10, 22, 0, tzinfo=timezone(timedelta(hours=-4)))
        end = datetime(2026, 6, 11, 8, 0, tzinfo=timezone(timedelta(hours=1)))
        night = sleep(start, end, "red-eye")
        decoded = record_from_dict(record_to_dict(night))
        assert isinstance(decoded, SleepSession)
        with HealthStore() as store:
            store.load([night], label="travel")
            (stored,) = store.read(start=night.day, end=night.day).sleep
        for copy in (decoded, stored):
            assert copy == night
            assert copy.start.utcoffset() == timedelta(hours=-4)
            assert copy.end.utcoffset() == timedelta(hours=1)
            assert copy.day == night.day


# ----------------------------------------------------- generator in a DST zone


class TestGeneratorWithIanaZone:
    START = date(2026, 3, 22)  # one week before the UK clocks change (2026-03-29)
    DAYS = 14

    @pytest.fixture(scope="class")
    @classmethod
    def data(cls):
        return generate(cls.START, cls.DAYS, seed=7, athlete=Athlete(timezone_name="Europe/London"))

    def test_offsets_follow_the_zone(self, data) -> None:
        offsets = [r["timezone_offset"] for r in data.sleep if not r["nap"]]
        assert offsets[:7] == ["+00:00"] * 7  # woke on 22nd..28th in GMT
        assert offsets[7:] == ["+01:00"] * (self.DAYS - 7)

    def test_wake_ups_stay_on_the_local_routine(self, data) -> None:
        for record in data.sleep:
            if record["nap"]:
                continue
            end = datetime.fromisoformat(record["end"]).astimezone(LONDON)
            assert time(5, 45) <= end.time() <= time(10, 0), record["end"]

    def test_durations_are_elapsed_time(self, data) -> None:
        for record in data.sleep:
            start = datetime.fromisoformat(record["start"])
            end = datetime.fromisoformat(record["end"])
            in_bed = record["score"]["stage_summary"]["total_in_bed_time_milli"]
            assert (end - start).total_seconds() * 1000 == in_bed

    def test_exactly_one_night_per_local_day(self, data) -> None:
        dataset = WhoopConnector().parse(data.to_export())
        nights = Counter(s.day for s in dataset.sleep if not s.is_nap)
        expected = {self.START + timedelta(days=i) for i in range(self.DAYS)}
        assert set(nights) == expected
        assert set(nights.values()) == {1}
        assert {r.day for r in dataset.recovery} <= expected

    def test_export_period_is_local_midnight_to_local_midnight(self, data) -> None:
        period = data.to_export()["period"]
        start = datetime.fromisoformat(period["start"])
        end = datetime.fromisoformat(period["end"])
        assert start.astimezone(LONDON).time() == end.astimezone(LONDON).time() == time(0)
        assert end - start == timedelta(days=self.DAYS, hours=-1)  # the lost hour

    def test_unknown_zone_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="unknown IANA time zone"):
            Athlete(timezone_name="Mars/Olympus_Mons")

    def test_fixed_offset_default_is_unchanged(self) -> None:
        data = generate(self.START, 3, seed=1)
        assert {r["timezone_offset"] for r in data.cycles + data.sleep} == {"+05:30"}


@pytest.mark.parametrize(
    ("offset", "label"),
    [
        (timedelta(0), "+00:00"),
        (timedelta(hours=5, minutes=30), "+05:30"),
        (timedelta(hours=-3, minutes=-30), "-03:30"),
        (timedelta(hours=14), "+14:00"),
        (timedelta(hours=-12), "-12:00"),
    ],
)
def test_format_offset(offset: timedelta, label: str) -> None:
    assert format_offset(offset) == label


def test_cli_accepts_a_zone(tmp_path, capsys) -> None:
    from whoop_exporter.sample import main

    out = tmp_path / "export.json"
    assert main(["--start", "2026-10-23", "--days", "4", "--timezone", "Europe/London",
                 "--out", str(out)]) == 0  # fmt: skip
    dataset = WhoopConnector().load(out)
    offsets = sorted({s.end.utcoffset() for s in dataset.sleep})
    assert offsets == [timedelta(0), timedelta(hours=1)]


def test_cli_rejects_an_unknown_zone(capsys) -> None:
    from whoop_exporter.sample import main

    with pytest.raises(SystemExit) as exc:
        main(["--timezone", "Not/A_Zone"])
    assert exc.value.code == 2
    assert "unknown IANA time zone" in capsys.readouterr().err
