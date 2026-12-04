"""Data-quality checks: each rule, the report, the CLI gate and the pipeline output.

Every record here is synthetic and built inline; the end-to-end checks run on
the committed synthetic sample and fixtures.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from health_pipeline.connectors import get_connector
from health_pipeline.quality import (
    CHECKS,
    QUALITY_REPORT_VERSION,
    FailOn,
    Issue,
    QualityOptions,
    QualityReport,
    Severity,
    check_dataset,
)
from health_pipeline.quality.__main__ import main as quality_main
from health_pipeline.schema import (
    DailyActivity,
    DailyRecovery,
    HealthDataset,
    SleepSession,
    Source,
    Sport,
    UnifiedRecord,
    Workout,
)
from whoop_exporter.sample import SAMPLE_EXPORT_PATH

FIXTURES = Path(__file__).parent / "fixtures"
IST = timezone(timedelta(hours=5, minutes=30))
DAY = date(2026, 3, 2)


def _at(day: date, hour: float, tz: timezone = IST) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(hours=hour)


def night(
    day: date = DAY,
    *,
    source: Source = Source.WHOOP,
    source_id: str | None = None,
    bed: float = -1.5,  # hours relative to midnight of `day` (23:30 the evening before)
    hours: float = 8.0,
    is_nap: bool = False,
    **kwargs: Any,
) -> SleepSession:
    start = _at(day, bed)
    in_bed = round(hours * 3600)
    return SleepSession(
        source=source,
        source_id=source_id or f"sleep-{day}-{bed}",
        start=start,
        end=start + timedelta(seconds=in_bed),
        is_nap=is_nap,
        time_in_bed_s=in_bed,
        **kwargs,
    )


def recovery(day: date = DAY, *, source: Source = Source.WHOOP, **kwargs: Any) -> DailyRecovery:
    defaults: dict[str, Any] = {"readiness_score": 64, "resting_hr_bpm": 54, "hrv_rmssd_ms": 72}
    return DailyRecovery(source=source, day=day, **(defaults | kwargs))


def activity(day: date = DAY, **kwargs: Any) -> DailyActivity:
    return DailyActivity(source=Source.WHOOP, day=day, **kwargs)


def workout(minutes: float = 45, **kwargs: Any) -> Workout:
    start = _at(DAY, 7)
    return Workout(
        source=Source.WHOOP,
        source_id=kwargs.pop("source_id", "w1"),
        start=start,
        end=start + timedelta(minutes=minutes),
        sport=Sport.RUNNING,
        **kwargs,
    )


def checks_of(*records: UnifiedRecord, **options: Any) -> list[tuple[str, Severity]]:
    report = check_dataset(HealthDataset.of(records), QualityOptions(**options))
    return [(i.check, i.severity) for i in report.issues]


# ------------------------------------------------------------------ clean data


@pytest.mark.parametrize(
    ("source", "path"),
    [
        (Source.WHOOP, SAMPLE_EXPORT_PATH),
        (Source.OURA, FIXTURES / "oura" / "oura_export.json"),
        (Source.APPLE_HEALTH, FIXTURES / "apple_health" / "export.xml"),
    ],
)
def test_committed_sample_and_fixtures_are_clean(source: Source, path: Path) -> None:
    """No false positives on realistic data: every check stays quiet."""
    report = check_dataset(get_connector(source).load(path))
    assert report.issues == ()
    assert report.ok


def test_a_typical_day_has_no_issues() -> None:
    assert (
        checks_of(
            night(time_asleep_s=27_000, light_s=14_000, deep_s=6_000, rem_s=7_000, awake_s=1_800),
            recovery(),
            activity(average_hr_bpm=72, max_hr_bpm=165, steps=9_000, total_energy_kj=10_500),
            workout(average_hr_bpm=150, max_hr_bpm=178),
        )
        == []
    )


# ------------------------------------------------------------------ plausibility


@pytest.mark.parametrize(
    ("record", "field"),
    [
        (recovery(resting_hr_bpm=118), "resting_hr_bpm"),
        (recovery(resting_hr_bpm=25), "resting_hr_bpm"),
        (recovery(hrv_rmssd_ms=0.072), "hrv_rmssd_ms"),  # seconds stored as ms
        (recovery(spo2_pct=0.97), "spo2_pct"),  # a 0-1 fraction stored as a percentage
        (recovery(skin_temp_deviation_c=5.5), "skin_temp_deviation_c"),
        (night(respiratory_rate_bpm=45), "respiratory_rate_bpm"),
        (activity(total_energy_kj=43_932), "total_energy_kj"),  # kJ converted twice
        (activity(steps=250_000), "steps"),
        (workout(max_hr_bpm=260), "max_hr_bpm"),
    ],
)
def test_implausible_values_are_warnings(record: UnifiedRecord, field: str) -> None:
    report = check_dataset(HealthDataset.of([record]))
    (issue,) = report.issues
    assert (issue.check, issue.severity) == ("implausible_value", Severity.WARNING)
    assert issue.message.startswith(f"{field}=")
    assert issue.value == getattr(record, field)
    assert report.ok, "warnings alone never fail the default gate"


def test_range_bounds_are_inclusive() -> None:
    assert checks_of(recovery(resting_hr_bpm=30, spo2_pct=85), recovery(DAY + timedelta(1),
                     resting_hr_bpm=110, spo2_pct=100)) == []  # fmt: skip


def test_ranges_are_configurable() -> None:
    assert checks_of(recovery(resting_hr_bpm=118), ranges=()) == []


@pytest.mark.parametrize("make", [activity, workout])
def test_average_heart_rate_above_maximum_is_an_error(make: Any) -> None:
    assert checks_of(make(average_hr_bpm=170, max_hr_bpm=150)) == [
        ("heart_rate_order", Severity.ERROR)
    ]


# ------------------------------------------------------------------ sleep


def test_overlapping_sleeps_from_one_source_are_an_error() -> None:
    """The same night re-imported under a new id would be counted twice."""
    first = night(source_id="a")
    duplicate = night(source_id="b", bed=-1.0)
    report = check_dataset(HealthDataset.of([first, duplicate]))
    (issue,) = report.errors
    assert issue.check == "sleep_overlap"
    assert issue.record == "sleep whoop:b"
    assert "sleep whoop:a" in issue.message
    assert issue.value == pytest.approx(7.5 * 3600)


def test_a_long_sleep_swallowing_two_short_ones_flags_both() -> None:
    long = night(source_id="long", bed=-2, hours=10)
    inner = [night(source_id=f"in{i}", bed=b, hours=1, is_nap=True) for i, b in enumerate((1, 4))]
    report = check_dataset(HealthDataset.of([long, *inner]))
    assert sorted(i.record for i in report.errors) == ["sleep whoop:in0", "sleep whoop:in1"]


def test_back_to_back_sleeps_and_other_sources_do_not_overlap() -> None:
    nap = night(source_id="nap", bed=14, hours=1, is_nap=True)
    touching = night(source_id="touch", bed=15 - 4 / 60, hours=1, is_nap=True)  # 4 min overlap
    oura_same_night = night(source=Source.OURA, source_id="oura")
    assert checks_of(night(), nap, touching, oura_same_night) == []


@pytest.mark.parametrize(
    ("hours", "is_nap", "flagged"),
    [(1.5, False, True), (2, False, False), (14, False, False), (15, False, True),
     (4, True, False), (5, True, True), (0.3, True, False)],
)  # fmt: skip
def test_sleep_duration_bounds(hours: float, is_nap: bool, flagged: bool) -> None:
    expected = [("sleep_duration", Severity.WARNING)] if flagged else []
    assert checks_of(night(hours=hours, is_nap=is_nap, bed=13 if is_nap else -1.5)) == expected


def test_stage_totals_must_match_time_asleep() -> None:
    stages = {"light_s": 14_000, "deep_s": 6_000, "rem_s": 7_000}  # 27 000 s
    assert checks_of(night(time_asleep_s=27_200, **stages)) == []  # within 5 min
    assert checks_of(night(time_asleep_s=24_000, **stages)) == [("sleep_stages", Severity.WARNING)]


def test_stage_totals_must_fit_in_bed() -> None:
    record = night(hours=7, time_asleep_s=25_000, light_s=13_000, deep_s=6_000, rem_s=6_000,
                   awake_s=3_000)  # fmt: skip
    assert checks_of(record) == [("sleep_stages", Severity.WARNING)]


def test_partial_stages_are_not_checked() -> None:
    assert checks_of(night(time_asleep_s=27_000, light_s=1_000, deep_s=None, rem_s=1_000)) == []


# ------------------------------------------------------------------ workouts


@pytest.mark.parametrize(("minutes", "flagged"), [(0, True), (1, False), (720, False), (721, True)])
def test_workout_duration_bounds(minutes: float, flagged: bool) -> None:
    expected = [("workout_duration", Severity.WARNING)] if flagged else []
    assert checks_of(workout(minutes)) == expected


# ------------------------------------------------------------------ coverage and freshness


def test_coverage_gaps_are_reported_once_per_gap() -> None:
    days = [DAY + timedelta(n) for n in (0, 1, 5, 7)]
    report = check_dataset(HealthDataset.of(recovery(d) for d in days))
    assert [(i.day, i.value, i.message) for i in report.issues] == [
        (date(2026, 3, 4), 3.0, "no data for 3 days (2026-03-04 to 2026-03-06)"),
        (date(2026, 3, 8), 1.0, "no data for 1 day (2026-03-08)"),
    ]
    assert report.coverage["whoop"].days_with_data == 4
    assert report.coverage["whoop"].span_days == 8


def test_coverage_is_per_source() -> None:
    """Oura missing a day WHOOP has is not a gap: each source has its own span."""
    records = [recovery(DAY), recovery(DAY + timedelta(2)), recovery(DAY + timedelta(1),
               source=Source.OURA)]  # fmt: skip
    assert checks_of(*records) == [("coverage_gap", Severity.WARNING)]


def test_freshness_is_only_checked_with_as_of() -> None:
    assert checks_of(recovery()) == []
    assert checks_of(recovery(), as_of=DAY + timedelta(3)) == []
    assert checks_of(recovery(), as_of=DAY + timedelta(4)) == [("stale_source", Severity.ERROR)]
    assert checks_of(recovery(), as_of=DAY + timedelta(4), max_staleness_days=4) == []


def test_stale_sources_are_reported_individually() -> None:
    records = [recovery(DAY), recovery(DAY + timedelta(10), source=Source.OURA)]
    report = check_dataset(HealthDataset.of(records), QualityOptions(as_of=DAY + timedelta(10)))
    assert [(i.check, i.source) for i in report.issues] == [("stale_source", "whoop")]


def test_future_dated_records_are_errors() -> None:
    assert checks_of(recovery(DAY + timedelta(1)), as_of=DAY) == []  # wearer east of the checker
    assert checks_of(recovery(DAY + timedelta(2)), as_of=DAY) == [("future_record", Severity.ERROR)]


def test_options_are_validated() -> None:
    with pytest.raises(ValueError, match="max_staleness_days"):
        QualityOptions(max_staleness_days=-1)
    with pytest.raises(ValueError, match="min_night"):
        QualityOptions(min_night=timedelta(hours=9), max_night=timedelta(hours=8))


# ------------------------------------------------------------------ report


def _messy() -> HealthDataset:
    return HealthDataset.of(
        [
            recovery(DAY, resting_hr_bpm=120),
            recovery(DAY + timedelta(3)),
            night(source_id="a"),
            night(source_id="b", bed=-1),
            activity(DAY, average_hr_bpm=170, max_hr_bpm=150),
        ]
    )


def test_errors_sort_first_then_by_source_and_day() -> None:
    report = check_dataset(_messy())
    assert [(i.severity.value, i.check, i.day.isoformat()) for i in report.issues] == [
        ("error", "heart_rate_order", "2026-03-02"),
        ("error", "sleep_overlap", "2026-03-02"),
        ("warning", "implausible_value", "2026-03-02"),
        ("warning", "coverage_gap", "2026-03-03"),
    ]
    assert report.summary() == "2 errors, 2 warnings"
    assert report.by_check() == {
        "coverage_gap": 1, "heart_rate_order": 1, "implausible_value": 1, "sleep_overlap": 1,
    }  # fmt: skip


def test_report_is_deterministic_regardless_of_input_order() -> None:
    records = list(_messy())
    forward = check_dataset(HealthDataset.of(records)).to_dict()
    backward = check_dataset(HealthDataset.of(reversed(records))).to_dict()
    assert forward == backward


@pytest.mark.parametrize(
    ("fail_on", "errors", "warnings", "fails"),
    [("error", 1, 0, True), ("error", 0, 1, False), ("warning", 0, 1, True),
     ("warning", 0, 0, False), ("never", 3, 3, False)],
)  # fmt: skip
def test_fail_on(fail_on: str, errors: int, warnings: int, fails: bool) -> None:
    def issue(severity: Severity, n: int) -> Issue:
        return Issue("whoop", DAY + timedelta(n), "x", None, severity, "m")

    issues = [issue(Severity.ERROR, n) for n in range(errors)]
    issues += [issue(Severity.WARNING, n) for n in range(warnings)]
    report = QualityReport(issues=tuple(issues), coverage={})
    assert report.fails(FailOn(fail_on)) is fails
    assert report.fails(fail_on) is fails


def test_to_dict_shape() -> None:
    data = check_dataset(_messy(), QualityOptions(as_of=DAY + timedelta(3))).to_dict()
    assert data["version"] == QUALITY_REPORT_VERSION
    assert data["as_of"] == "2026-03-05"
    assert data["ok"] is False
    assert data["counts"]["error"] == 2
    assert data["sources"]["whoop"] == {
        "records": 5, "first_day": "2026-03-02", "last_day": "2026-03-05",
        "days_with_data": 2, "span_days": 4,
    }  # fmt: skip
    assert data["issues"][0] == {
        "check": "heart_rate_order",
        "severity": "error",
        "source": "whoop",
        "day": "2026-03-02",
        "record": "activity whoop 2026-03-02",
        "message": "average_hr_bpm=170 is above max_hr_bpm=150",
        "value": 170.0,
    }
    json.dumps(data)  # JSON-safe


def test_markdown_report() -> None:
    text = check_dataset(_messy()).to_markdown(max_issues=2)
    assert text.startswith("# Data quality: FAILED (2 errors, 2 warnings)\n")
    assert "| whoop | 5 | 2026-03-02 | 2026-03-05 | 2/4 |" in text
    assert "| error | sleep_overlap | whoop | 2026-03-02 | sleep whoop:b |" in text
    assert "…and 2 more (see the JSON report)." in text


def test_markdown_report_for_clean_and_empty_data() -> None:
    assert "No issues found." in check_dataset(HealthDataset.of([recovery()])).to_markdown()
    empty = check_dataset(HealthDataset())
    assert empty.ok
    assert "No records." in empty.to_markdown()


def test_custom_check_list() -> None:
    assert len(CHECKS) == 8
    report = check_dataset(_messy(), checks=[CHECKS[0]])
    assert {i.check for i in report.issues} == {"implausible_value"}


# ------------------------------------------------------------------ CLI


def _write_export(tmp_path: Path, records: list[UnifiedRecord]) -> Path:
    """A WHOOP-shaped export is overkill here: go through the DuckDB store instead."""
    from health_pipeline.store import HealthStore

    db = tmp_path / "health.duckdb"
    with HealthStore(db) as store:
        store.load(HealthDataset.of(records), label="test")
    return db


def test_cli_passes_on_the_sample(capsys: pytest.CaptureFixture[str]) -> None:
    assert quality_main(["--whoop", str(SAMPLE_EXPORT_PATH)]) == 0
    assert capsys.readouterr().out.startswith("# Data quality: OK (0 errors, 0 warnings)")


def test_cli_freshness_gate_fails_on_old_data(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["--whoop", str(SAMPLE_EXPORT_PATH), "--as-of", "2026-02-10", "--format", "json"]
    assert quality_main(argv) == 1
    report = json.loads(capsys.readouterr().out)
    assert [i["check"] for i in report["issues"]] == ["stale_source"]
    assert quality_main([*argv, "--max-staleness-days", "9"]) == 0


def test_cli_reads_a_store_and_writes_a_file(tmp_path: Path) -> None:
    db = _write_export(tmp_path, [recovery(resting_hr_bpm=120)])
    out = tmp_path / "reports" / "quality.json"
    assert quality_main(["--duckdb", str(db), "--format", "json", "-o", str(out)]) == 0
    assert json.loads(out.read_text())["counts"]["warning"] == 1
    assert quality_main(["--duckdb", str(db), "--fail-on", "warning", "-o", str(out)]) == 1
    assert out.read_text().startswith("# Data quality: OK (0 errors, 1 warning)")


def test_cli_input_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert quality_main(["--duckdb", str(tmp_path / "missing.duckdb")]) == 2
    assert "no DuckDB store" in capsys.readouterr().err
    assert not (tmp_path / "missing.duckdb").exists()

    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert quality_main(["--whoop", str(bad)]) == 2


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--whoop", "x.json", "--duckdb", "h.duckdb"],
        ["--whoop", "x.json", "--as-of", "yesterday"],
        ["--whoop", "x.json", "--max-staleness-days", "-1"],
        ["--whoop", "x.json", "--fail-on", "sometimes"],
    ],
)
def test_cli_usage_errors(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        quality_main(argv)
    assert exc.value.code == 2


def test_cli_as_of_today(monkeypatch: pytest.MonkeyPatch) -> None:
    import health_pipeline.quality.__main__ as cli

    class FixedDate(date):
        @classmethod
        def today(cls) -> FixedDate:
            return cls(2026, 2, 2)

    monkeypatch.setattr(cli, "date", FixedDate)
    assert quality_main(["--whoop", str(SAMPLE_EXPORT_PATH), "--as-of", "today"]) == 0
