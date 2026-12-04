"""``python -m health_pipeline.run``: the one-command pipeline behind ``docker compose up``."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from health_pipeline.files import atomic_write_text
from health_pipeline.run import (
    DAILY_PATH,
    DB_NAME,
    DEFAULT_SAMPLE,
    INSIGHTS_DIR,
    QUALITY_PATH,
    main,
    run,
)
from health_pipeline.schema import Source
from health_pipeline.store import HealthStore

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMITTED_DAILY = REPO_ROOT / "dashboard" / "public" / "data" / "daily.json"
SAMPLE_INSIGHTS = REPO_ROOT / "sample_data" / "insights"
FIXTURES = Path(__file__).parent / "fixtures"


def _snapshot(root: Path) -> dict[str, bytes]:
    """Every published file (the store is binary and has its own tests)."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != DB_NAME
    }


def test_default_run_uses_the_committed_sample(tmp_path: Path) -> None:
    assert DEFAULT_SAMPLE == REPO_ROOT / "sample_data" / "whoop_sample_export.json"
    assert main(["--data-dir", str(tmp_path)]) == 0

    assert (tmp_path / DB_NAME).is_file()
    weeks = sorted(p.name for p in (tmp_path / INSIGHTS_DIR).iterdir())
    assert weeks == [
        f"insights-2026-W0{n}-whoop.{ext}" for n in (2, 3, 4, 5) for ext in ("json", "md")
    ]
    # Everything published sits under public/, never next to or inside the store.
    assert {p.parts[0] for p in map(Path, _snapshot(tmp_path))} == {"public"}


def test_daily_view_round_trips_through_duckdb(tmp_path: Path) -> None:
    """The dashboard gets the store's view, which equals the export's view.

    The values match exactly; only the JSON spelling of integral readings
    differs (``69.0`` vs ``69``), because the store keeps metrics as DOUBLE.
    """
    run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)])
    served = json.loads((tmp_path / DAILY_PATH).read_text(encoding="utf-8"))
    assert served == json.loads(COMMITTED_DAILY.read_text(encoding="utf-8"))


def test_insights_match_the_committed_sample_report(tmp_path: Path) -> None:
    run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)])
    for committed in SAMPLE_INSIGHTS.iterdir():
        assert (tmp_path / INSIGHTS_DIR / committed.name).read_bytes() == committed.read_bytes()


def test_rerun_is_a_no_op(tmp_path: Path) -> None:
    first = run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)])
    before = _snapshot(tmp_path)
    second = run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)])

    assert "109 new" in first.loads[0]
    assert "skipped (already loaded in run 1)" in second.loads[0]
    assert _snapshot(tmp_path) == before
    with HealthStore(tmp_path / DB_NAME) as store:
        assert len(store.runs()) == 1


def test_force_reloads_without_changing_output(tmp_path: Path) -> None:
    run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)])
    before = _snapshot(tmp_path)
    forced = run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)], force=True)
    assert "0 new, 0 updated, 109 unchanged" in forced.loads[0]
    assert _snapshot(tmp_path) == before


def test_later_exports_add_to_the_store_rather_than_replace_it(tmp_path: Path) -> None:
    run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)])
    result = main(["--data-dir", str(tmp_path), "--oura", str(FIXTURES / "oura/oura_export.json")])
    assert result == 0

    daily = json.loads((tmp_path / DAILY_PATH).read_text(encoding="utf-8"))
    sources = set().union(*(d.keys() for d in daily.values()))
    assert sources == {"whoop", "oura"}  # WHOOP from the first run is still there
    assert (tmp_path / INSIGHTS_DIR / "insights-2026-W02-oura.json").is_file()


def test_all_three_sources_in_one_run(tmp_path: Path) -> None:
    result = run(
        tmp_path,
        [
            (Source.WHOOP, DEFAULT_SAMPLE),
            (Source.OURA, FIXTURES / "oura/oura_export.json"),
            (Source.APPLE_HEALTH, FIXTURES / "apple_health/export.xml"),
        ],
    )
    assert set(result.sources) == {"whoop", "oura", "apple_health"}
    assert result.days == 28
    assert "whoop 2026-01-05..2026-02-01" in result.summary()


def test_no_narrative(tmp_path: Path) -> None:
    assert main(["--data-dir", str(tmp_path), "--narrative", "none"]) == 0
    report = json.loads((tmp_path / INSIGHTS_DIR / "insights-2026-W04-whoop.json").read_text())
    assert report["narrative"] is None


def test_short_history_still_publishes_the_daily_view(tmp_path: Path) -> None:
    """Too few days for a weekly report is not an error: the dashboard still gets data."""
    result = run(tmp_path, [(Source.APPLE_HEALTH, FIXTURES / "apple_health/export.xml")])
    assert result.days > 0
    assert (tmp_path / DAILY_PATH).is_file()


def test_missing_export_fails_cleanly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--data-dir", str(tmp_path), "--whoop", str(tmp_path / "nope.json")]) == 2
    assert "error:" in capsys.readouterr().err
    assert not (tmp_path / DAILY_PATH).exists()


def test_data_dir_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main([])
    assert "--data-dir" in capsys.readouterr().err


# ------------------------------------------------------------- atomic writes


def test_atomic_write_replaces_and_leaves_no_temp_files(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "daily.json"
    atomic_write_text(target, "old\n")
    atomic_write_text(target, "new\n")
    assert target.read_text() == "new\n"
    assert [p.name for p in target.parent.iterdir()] == ["daily.json"]
    # Readable by the dashboard's (different) nginx user, unlike mkstemp's 0600.
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o644


def test_atomic_write_keeps_the_old_file_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "daily.json"
    atomic_write_text(target, "old\n")

    def boom(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        atomic_write_text(target, "new\n")
    assert target.read_text() == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["daily.json"]


def test_run_publishes_the_quality_report(tmp_path: Path) -> None:
    result = run(tmp_path, [(Source.WHOOP, DEFAULT_SAMPLE)])
    published = json.loads((tmp_path / QUALITY_PATH).read_text(encoding="utf-8"))
    assert published == result.quality.to_dict()
    assert published["ok"] is True
    assert published["sources"]["whoop"]["days_with_data"] == 28
    assert "data quality: 0 errors, 0 warnings" in result.summary()


def test_run_reports_but_does_not_fail_on_issues(tmp_path: Path) -> None:
    """A bad night must not stop the dashboard from updating."""
    oura = FIXTURES / "oura" / "oura_export.json"
    data = json.loads(oura.read_text(encoding="utf-8"))
    for item in data["sleep"]["data"]:
        if "lowest_heart_rate" in item:
            item["lowest_heart_rate"] = 118  # a fever, or a loose ring
    messy = tmp_path / "oura.json"
    messy.write_text(json.dumps(data), encoding="utf-8")

    result = run(tmp_path / "out", [(Source.OURA, messy)])
    published = json.loads((tmp_path / "out" / QUALITY_PATH).read_text(encoding="utf-8"))
    assert result.days > 0
    assert published["ok"] is True  # warnings only
    assert published["counts"]["by_check"]["implausible_value"] >= 1
