"""``python -m health_pipeline.upgrade``: JSON and DuckDB files, backups and dry runs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from health_pipeline.connectors import get_connector
from health_pipeline.schema import SCHEMA_VERSION, HealthDataset
from health_pipeline.store import SCHEMA_VERSION as STORE_VERSION
from health_pipeline.store import HealthStore
from health_pipeline.upgrade import main, store_version
from whoop_exporter.sample import SAMPLE_EXPORT_PATH


@pytest.fixture(scope="module")
def dataset() -> HealthDataset:
    return get_connector("whoop").load(SAMPLE_EXPORT_PATH)


@pytest.fixture
def v1_json(tmp_path: Path, dataset: HealthDataset) -> Path:
    payload = dataset.to_dict()
    old = {k: payload[k] for k in ("sources", "records")} | {"schema_version": 1}
    path = tmp_path / "unified.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    return path


@pytest.fixture
def v1_store(tmp_path: Path, dataset: HealthDataset) -> Path:
    path = tmp_path / "health.duckdb"
    with HealthStore(path) as store:
        store.load(dataset, label="seed")
        store.connection.execute("DROP TABLE export_partitions")
        store.connection.execute("DELETE FROM schema_migrations WHERE version = 2")
    assert store_version(path) == 1
    return path


def test_json_is_upgraded_in_place_with_a_backup(v1_json: Path, dataset: HealthDataset) -> None:
    original = v1_json.read_bytes()
    assert main([str(v1_json)]) == 0
    upgraded = json.loads(v1_json.read_text())
    assert upgraded["schema_version"] == SCHEMA_VERSION
    assert HealthDataset.from_dict(upgraded).sorted().to_dict() == dataset.sorted().to_dict()
    assert v1_json.with_name("unified.json.v1.bak").read_bytes() == original


def test_store_is_migrated_with_a_backup(v1_store: Path, dataset: HealthDataset) -> None:
    assert main([str(v1_store)]) == 0
    assert store_version(v1_store) == STORE_VERSION
    assert v1_store.with_name("health.duckdb.v1.bak").exists()
    assert store_version(v1_store.with_name("health.duckdb.v1.bak")) == 1
    with HealthStore(v1_store) as store:
        assert store.read().sorted().to_dict() == dataset.sorted().to_dict()


def test_dry_run_changes_nothing(
    v1_json: Path, v1_store: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = v1_json.read_bytes()
    assert main(["--dry-run", str(v1_json), str(v1_store)]) == 0
    out = capsys.readouterr().out
    assert "would upgrade v1 -> v2" in out and "would migrate v1 -> v2" in out
    assert v1_json.read_bytes() == before
    assert store_version(v1_store) == 1
    assert not list(v1_json.parent.glob("*.bak"))


def test_current_files_are_left_alone(
    tmp_path: Path, dataset: HealthDataset, capsys: pytest.CaptureFixture[str]
) -> None:
    current = tmp_path / "now.json"
    current.write_text(json.dumps(dataset.to_dict()), encoding="utf-8")
    db = tmp_path / "now.duckdb"
    HealthStore(db).close()
    stamp = (current.stat().st_mtime_ns, db.stat().st_mtime_ns)
    assert main([str(current), str(db)]) == 0
    assert capsys.readouterr().out.count("already v2") == 2
    assert (current.stat().st_mtime_ns, db.stat().st_mtime_ns) == stamp
    assert not list(tmp_path.glob("*.bak"))


def test_no_backup_flag(v1_json: Path) -> None:
    assert main(["--no-backup", str(v1_json)]) == 0
    assert not list(v1_json.parent.glob("*.bak"))


def test_one_failure_does_not_stop_the_rest(
    tmp_path: Path, v1_json: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    future = tmp_path / "future.json"
    future.write_text(json.dumps({"schema_version": 99, "records": []}))
    notes = tmp_path / "notes.txt"
    notes.write_text("hi")
    missing = tmp_path / "missing.json"
    code = main([str(future), str(notes), str(missing), str(v1_json)])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.count("error:") == 3
    assert "upgraded v1 -> v2" in captured.out


def test_a_database_from_newer_code_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "future.duckdb"
    with HealthStore(db) as store:
        store.connection.execute(
            "INSERT INTO schema_migrations VALUES (?, 'future', now())", [STORE_VERSION + 1]
        )
    assert main([str(db)]) == 1
    assert "newer than this code" in capsys.readouterr().err


def test_a_duckdb_file_without_migrations_counts_as_version_zero(tmp_path: Path) -> None:
    import duckdb

    db = tmp_path / "blank.duckdb"
    duckdb.connect(str(db)).close()
    assert store_version(db) == 0
    assert main([str(db)]) == 0
    assert store_version(db) == STORE_VERSION
