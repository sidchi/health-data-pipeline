"""Cross-source reconciliation: selection, groups, tolerances, the report, the CLI and the run.

Unit tests build ``{day: {source: metrics}}`` views inline; the end-to-end tests
use the committed synthetic WHOOP sample and the Oura and Apple Health
fixtures, which overlap on 2026-01-05..07. All data is synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_pipeline.connectors import get_connector
from health_pipeline.reconcile import (
    DEFAULT_PREFERENCES,
    GROUPS,
    METRICS,
    RECONCILE_REPORT_VERSION,
    MetricKind,
    MetricPolicy,
    ReconcileOptions,
    Tolerance,
    reconcile,
    reconcile_daily,
    selection_units,
)
from health_pipeline.reconcile.__main__ import main as reconcile_main
from health_pipeline.reconcile.core import EXCLUDED_FIELDS, format_value
from health_pipeline.run import RECONCILED_PATH, run
from health_pipeline.schema import HealthDataset, Source
from whoop_exporter.sample import SAMPLE_EXPORT_PATH

FIXTURES = Path(__file__).parent / "fixtures"
OURA = FIXTURES / "oura" / "oura_export.json"
APPLE = FIXTURES / "apple_health" / "export.xml"
DAY = "2026-03-02"

Daily = dict[str, dict[str, dict[str, Any]]]


def one_day(**rows: dict[str, Any]) -> Daily:
    return {DAY: rows}


def all_sources() -> HealthDataset:
    return HealthDataset.merge(
        get_connector(Source.WHOOP).load(SAMPLE_EXPORT_PATH),
        get_connector(Source.OURA).load(OURA),
        get_connector(Source.APPLE_HEALTH).load(APPLE),
    )


# --- policy table -----------------------------------------------------------


def test_every_daily_field_has_a_deliberate_policy() -> None:
    """A new schema field must be classified here, not fall through to the default."""
    seen = {
        metric for rows in all_sources().daily().values() for row in rows.values() for metric in row
    }
    assert seen - EXCLUDED_FIELDS <= set(METRICS)


def test_groups_hold_known_pickable_metrics_once() -> None:
    members = [m for group in GROUPS.values() for m in group]
    assert len(members) == len(set(members))
    for metric in members:
        assert METRICS[metric].kind is not MetricKind.VENDOR_SCALE


def test_vendor_scores_are_not_selectable() -> None:
    units = selection_units()
    assert "readiness_score" not in units and "strain" not in units
    assert {"sleep", "naps", "steps", "resting_hr_bpm"} <= set(units)
    assert "sleep_deep_s" not in units  # configured through its group


def test_tolerance_uses_the_larger_of_absolute_and_relative() -> None:
    tol = Tolerance(absolute=1000, relative=0.15)
    assert tol.allowed([3000, 3500]) == 1000
    assert tol.allowed([10000, 12000]) == pytest.approx(1800)
    assert tol.allowed([-20, 5]) == 1000  # magnitude, not sign
    with pytest.raises(ValueError, match="non-negative"):
        Tolerance(absolute=-1)


def test_only_comparable_metrics_have_a_tolerance() -> None:
    with pytest.raises(ValueError, match="comparable"):
        MetricPolicy(MetricKind.COMPARABLE)
    with pytest.raises(ValueError, match="comparable"):
        MetricPolicy(MetricKind.SOURCE_SPECIFIC, Tolerance(1))


# --- options ------------------------------------------------------------------


def test_order_puts_preferences_first_and_never_drops_a_source() -> None:
    options = ReconcileOptions(
        priority=(Source.OURA,), preferences={"steps": (Source.APPLE_HEALTH,)}
    )
    assert options.order_for("steps") == (Source.APPLE_HEALTH, Source.OURA, Source.WHOOP)
    assert options.order_for("sleep") == (Source.OURA, Source.WHOOP, Source.APPLE_HEALTH)


def test_with_preferences_extends_the_defaults() -> None:
    options = ReconcileOptions.with_preferences(preferences={"sleep": [Source.OURA]})
    assert options.preferences["sleep"] == (Source.OURA,)
    assert options.preferences["steps"] == DEFAULT_PREFERENCES["steps"]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"priority": ()}, "at least one source"),
        ({"priority": (Source.OURA, Source.OURA)}, "duplicate"),
        ({"preferences": {"sleep_deep_s": (Source.OURA,)}}, "unknown metric or group"),
        ({"preferences": {"readiness_score": (Source.OURA,)}}, "unknown metric or group"),
        ({"preferences": {"steps": ()}}, "at least one source"),
        ({"tolerances": {"sleep_deep_s": Tolerance(60)}}, "not a comparable metric"),
    ],
)
def test_invalid_options_are_rejected(kwargs: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ReconcileOptions(**kwargs)


# --- selection --------------------------------------------------------------


def test_picks_by_priority_and_records_provenance() -> None:
    result = reconcile_daily(
        one_day(
            whoop={"resting_hr_bpm": 52.0, "hrv_rmssd_ms": 71.0},
            oura={"resting_hr_bpm": 54.0, "hrv_rmssd_ms": 66.0, "spo2_pct": 97.0},
        )
    )
    view = result.days[DAY]
    assert view.sources == ("oura", "whoop")
    assert view.values == {"resting_hr_bpm": 52.0, "hrv_rmssd_ms": 71.0, "spo2_pct": 97.0}
    assert view.provenance == {
        "resting_hr_bpm": "whoop",
        "hrv_rmssd_ms": "whoop",
        "spo2_pct": "oura",  # WHOOP had none, so the next source fills in
    }


def test_per_metric_preference_overrides_the_global_order() -> None:
    daily = one_day(oura={"steps": 8000}, apple_health={"steps": 8400})
    assert reconcile_daily(daily).days[DAY].provenance["steps"] == "apple_health"
    options = ReconcileOptions.with_preferences(preferences={"steps": [Source.OURA]})
    assert reconcile_daily(daily, options).days[DAY].provenance["steps"] == "oura"


def test_a_group_comes_from_one_source_even_when_it_has_gaps() -> None:
    """Stages from two devices would not add up, so a missing stage stays missing."""
    result = reconcile_daily(
        one_day(
            whoop={"sleep_time_in_bed_s": 28800, "sleep_time_asleep_s": 26000},
            oura={
                "sleep_time_in_bed_s": 28000,
                "sleep_time_asleep_s": 25500,
                "sleep_deep_s": 5400,
                "sleep_respiratory_rate_bpm": 14.5,
            },
        )
    )
    view = result.days[DAY]
    assert view.values["sleep_time_in_bed_s"] == 28800
    assert "sleep_deep_s" not in view.values
    # Respiratory rate is not part of the hypnogram, so it is picked on its own.
    assert view.provenance["sleep_respiratory_rate_bpm"] == "oura"


def test_a_group_falls_through_to_the_next_source_with_its_anchor() -> None:
    result = reconcile_daily(
        one_day(
            whoop={"nap_count": 1},  # naps but no main night
            oura={"sleep_time_in_bed_s": 28000, "sleep_deep_s": 5400},
        )
    )
    provenance = result.days[DAY].provenance
    assert provenance["sleep_time_in_bed_s"] == provenance["sleep_deep_s"] == "oura"
    assert provenance["nap_count"] == "whoop"


def test_a_partial_group_without_its_anchor_is_still_picked() -> None:
    result = reconcile_daily(one_day(oura={"sleep_deep_s": 5400}))
    assert result.days[DAY].provenance == {"sleep_deep_s": "oura"}


def test_vendor_scores_and_workouts_stay_out_of_the_best_view() -> None:
    result = reconcile_daily(
        one_day(
            whoop={"readiness_score": 80.0, "strain": 12.1, "workouts": [{"sport": "running"}]},
            oura={"readiness_score": 70.0, "activity_score": 88.0},
        )
    )
    assert result.days[DAY].values == {}
    assert result.disagreements == []


def test_unknown_metrics_are_picked_but_never_compared() -> None:
    result = reconcile_daily(one_day(whoop={"vo2max": 50.0}, oura={"vo2max": 30.0}))
    assert result.days[DAY].provenance == {"vo2max": "whoop"}
    assert result.disagreements == []


def test_none_values_are_skipped() -> None:
    result = reconcile_daily(one_day(whoop={"spo2_pct": None}, oura={"spo2_pct": 96.0}))
    assert result.days[DAY].provenance == {"spo2_pct": "oura"}


# --- disagreements --------------------------------------------------------------


def test_within_tolerance_is_not_flagged() -> None:
    result = reconcile_daily(
        one_day(whoop={"resting_hr_bpm": 52.0}, oura={"resting_hr_bpm": 57.0})  # exactly 5
    )
    assert result.disagreements == []
    assert result.days[DAY].flags == ()


def test_beyond_tolerance_is_flagged_with_every_value() -> None:
    result = reconcile_daily(
        one_day(
            whoop={"resting_hr_bpm": 52.0},
            oura={"resting_hr_bpm": 55.0},
            apple_health={"resting_hr_bpm": 61.5},
        )
    )
    [d] = result.disagreements
    assert (d.day, d.metric, d.chosen) == (DAY, "resting_hr_bpm", "whoop")
    assert d.values == {"whoop": 52.0, "oura": 55.0, "apple_health": 61.5}
    assert d.spread == pytest.approx(9.5)
    assert d.allowed == 5
    assert d.ratio == pytest.approx(1.9)
    assert result.days[DAY].flags == ("resting_hr_bpm",)
    assert result.flagged_days == [DAY]


def test_relative_tolerance_scales_with_the_value() -> None:
    small = one_day(oura={"steps": 3000}, apple_health={"steps": 3900})  # within the 1000 floor
    large = one_day(oura={"steps": 12000}, apple_health={"steps": 14500})  # > 15 % of 14500
    assert reconcile_daily(small).disagreements == []
    [d] = reconcile_daily(large).disagreements
    assert d.allowed == pytest.approx(2175)


def test_a_single_source_never_disagrees() -> None:
    assert reconcile_daily(one_day(whoop={"resting_hr_bpm": 200.0})).disagreements == []


def test_tolerances_can_be_tightened() -> None:
    daily = one_day(whoop={"resting_hr_bpm": 52.0}, oura={"resting_hr_bpm": 55.0})
    options = ReconcileOptions(tolerances={"resting_hr_bpm": Tolerance(absolute=2)})
    assert reconcile_daily(daily).disagreements == []
    assert [d.metric for d in reconcile_daily(daily, options).disagreements] == ["resting_hr_bpm"]


def test_source_specific_metrics_are_never_compared() -> None:
    result = reconcile_daily(
        one_day(whoop={"sleep_deep_s": 3600}, oura={"sleep_deep_s": 9000})  # 1.5 h apart
    )
    assert result.disagreements == []


# --- the report ----------------------------------------------------------------


def test_end_to_end_on_the_synthetic_sample_and_fixtures() -> None:
    result = reconcile(all_sources())
    assert len(result.days) == 28
    assert result.multi_source_days == 3
    jan6 = result.days["2026-01-06"]
    assert jan6.sources == ("apple_health", "oura", "whoop")
    assert jan6.provenance["steps"] == "apple_health"
    assert jan6.provenance["sleep_time_in_bed_s"] == "whoop"
    assert jan6.provenance["hrv_sdnn_ms"] == "apple_health"
    assert "readiness_score" not in jan6.values
    assert {d.metric for d in result.disagreements} == {
        "sleep_time_in_bed_s",
        "sleep_time_asleep_s",
        "steps",
    }
    assert result.flagged_days == ["2026-01-06", "2026-01-07"]
    # Single-source days are reported too, so the best view covers every day.
    assert result.days["2026-01-20"].sources == ("whoop",)


def test_report_dict_is_json_ready_and_order_independent() -> None:
    dataset = all_sources()
    reversed_dataset = HealthDataset.of(reversed(list(dataset)))
    first = reconcile(dataset).to_dict()
    assert first == reconcile(reversed_dataset).to_dict()
    assert json.loads(json.dumps(first)) == first
    assert first["reconcile_version"] == RECONCILE_REPORT_VERSION
    assert first["summary"] == {
        "days": 28,
        "multi_source_days": 3,
        "flagged_days": 2,
        "disagreements": 5,
        "by_metric": {"sleep_time_asleep_s": 2, "sleep_time_in_bed_s": 2, "steps": 1},
    }
    assert first["policy"]["priority"] == ["whoop", "oura", "apple_health"]
    assert "readiness_score" in first["policy"]["excluded"]
    assert first["provenance"]["steps"] == {"apple_health": 2, "oura": 1}
    assert first["days"]["2026-01-06"]["flags"] == [
        "sleep_time_asleep_s",
        "sleep_time_in_bed_s",
        "steps",
    ]


def test_best_daily_is_the_flat_chart_shape() -> None:
    result = reconcile_daily(one_day(whoop={"resting_hr_bpm": 52.0}, oura={"steps": 9000}))
    assert result.best_daily() == {DAY: {"resting_hr_bpm": 52.0, "steps": 9000}}


def test_markdown_report() -> None:
    text = reconcile(all_sources()).to_markdown()
    assert "28 days, 3 with several sources, 5 disagreements on 2 days." in text
    assert (
        "| 2026-01-06 | `steps` | apple_health 9,500 steps, oura 4,300 steps | apple_health |"
        in text
    )
    assert "| `steps` | apple_health 2, oura 1 |" in text
    clean = reconcile_daily(one_day(whoop={"resting_hr_bpm": 52.0})).to_markdown()
    assert "No disagreements beyond tolerance." in clean


@pytest.mark.parametrize(
    ("metric", "value", "text"),
    [
        ("sleep_time_in_bed_s", 27000, "7h 30m"),
        ("sleep_time_in_bed_s", 2700, "45m"),
        ("steps", 12345, "12,345 steps"),
        ("resting_hr_bpm", 52.5, "52.5 bpm"),
        ("nap_count", 2, "2"),
        ("unknown_metric", 1.5, "1.5"),
    ],
)
def test_format_value(metric: str, value: float, text: str) -> None:
    assert format_value(metric, value) == text


# --- CLI ------------------------------------------------------------------------


def _inputs() -> list[str]:
    return ["--whoop", str(SAMPLE_EXPORT_PATH), "--oura", str(OURA), "--apple-health", str(APPLE)]


def test_cli_prints_markdown(capsys: pytest.CaptureFixture[str]) -> None:
    assert reconcile_main(_inputs()) == 0
    assert "# Cross-source reconciliation" in capsys.readouterr().out


def test_cli_writes_json_with_preferences(tmp_path: Path) -> None:
    out = tmp_path / "nested" / "reconciled.json"
    argv = [*_inputs(), "--priority", "oura,whoop", "--prefer", "steps=oura", "--format", "json"]
    assert reconcile_main([*argv, "-o", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["policy"]["priority"] == ["oura", "whoop"]
    assert data["policy"]["preferences"]["steps"] == ["oura"]
    assert data["days"]["2026-01-06"]["provenance"]["sleep_time_in_bed_s"] == "oura"
    assert data["days"]["2026-01-06"]["provenance"]["steps"] == "oura"


def test_cli_can_gate_on_disagreements(tmp_path: Path) -> None:
    out = tmp_path / "report.md"
    assert reconcile_main([*_inputs(), "--fail-on-disagreement", "-o", str(out)]) == 1
    assert "## Disagreements" in out.read_text(encoding="utf-8")
    assert reconcile_main(["--whoop", str(SAMPLE_EXPORT_PATH), "--fail-on-disagreement"]) == 0


@pytest.mark.parametrize(
    "argv",
    [
        ["--priority", "fitbit"],
        ["--prefer", "steps"],
        ["--prefer", "=oura"],
        ["--prefer", "sleep_deep_s=oura"],
        ["--priority", "oura,oura"],
    ],
)
def test_cli_rejects_bad_options(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        reconcile_main(["--whoop", str(SAMPLE_EXPORT_PATH), *argv])
    assert exc.value.code == 2


def test_cli_needs_exactly_one_kind_of_input(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        reconcile_main([])
    with pytest.raises(SystemExit):
        reconcile_main(["--whoop", str(SAMPLE_EXPORT_PATH), "--duckdb", str(tmp_path / "x.db")])


def test_cli_reports_unreadable_input(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert reconcile_main(["--duckdb", str(tmp_path / "missing.duckdb")]) == 2
    assert "no DuckDB store" in capsys.readouterr().err


def test_cli_reads_a_store(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    from health_pipeline.store import HealthStore

    db = tmp_path / "health.duckdb"
    with HealthStore(db) as store:
        store.load_file(SAMPLE_EXPORT_PATH, Source.WHOOP)
        store.load_file(OURA, Source.OURA)
    out = tmp_path / "r.json"
    assert reconcile_main(["--duckdb", str(db), "--format", "json", "-o", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["summary"]["multi_source_days"] == 3


# --- the pipeline run -----------------------------------------------------------------


def test_run_publishes_the_reconciliation(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    inputs = [(Source.WHOOP, SAMPLE_EXPORT_PATH), (Source.OURA, OURA), (Source.APPLE_HEALTH, APPLE)]
    result = run(tmp_path, inputs)
    path = tmp_path / RECONCILED_PATH
    first = path.read_bytes()
    assert json.loads(first) == result.reconciliation.to_dict()
    assert result.reconciliation.multi_source_days == 3
    assert "reconciliation: 28 days, 3 with several sources" in result.summary()

    run(tmp_path, inputs)  # everything skipped: the output must not change
    assert path.read_bytes() == first
