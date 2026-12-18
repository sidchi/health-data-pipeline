"""Partitioned Parquet export: layout, round trips, incrementality and crash safety.

Inputs are the synthetic WHOOP sample plus the Oura / Apple Health fixtures.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import date
from pathlib import Path

import duckdb
import pytest

from health_pipeline.__main__ import main as cli
from health_pipeline.connectors import get_connector
from health_pipeline.parquet import (
    MANIFEST,
    PART_NAME,
    export_parquet,
    partition_dir,
    read_manifest,
    read_parquet,
)
from health_pipeline.schema import HealthDataset, SchemaError, Source
from health_pipeline.store import HealthStore
from whoop_exporter.sample import SAMPLE_EXPORT_PATH

FIXTURES = Path(__file__).parent / "fixtures"
INPUTS = {
    Source.WHOOP: SAMPLE_EXPORT_PATH,
    Source.OURA: FIXTURES / "oura" / "oura_export.json",
    Source.APPLE_HEALTH: FIXTURES / "apple_health" / "export.xml",
}


@pytest.fixture
def store() -> HealthStore:
    with HealthStore() as s:
        for source, path in INPUTS.items():
            s.load_file(path, source)
        yield s


def as_dict(dataset: HealthDataset) -> dict:
    return dataset.sorted().to_dict()


def parts(root: Path) -> list[Path]:
    return sorted(root.rglob(PART_NAME))


class TestLayout:
    def test_hive_partitions_by_source_and_month(self, store: HealthStore, tmp_path: Path) -> None:
        result = export_parquet(store, tmp_path)
        assert result.written == len(parts(tmp_path)) > 0
        assert result.rows_written == sum(store.counts().values())
        expected = partition_dir(tmp_path.resolve(), "daily_recovery", "whoop", date(2026, 1, 1))
        assert (expected / PART_NAME).is_file()
        assert all(p.parent.name.startswith("month=") for p in parts(tmp_path))
        assert all(p.parent.parent.name.startswith("source=") for p in parts(tmp_path))

    def test_partition_columns_are_in_the_path_only(
        self, store: HealthStore, tmp_path: Path
    ) -> None:
        export_parquet(store, tmp_path)
        any_part = next(iter(parts(tmp_path)))
        columns = [
            r[0]
            for r in duckdb.execute(
                f"DESCRIBE SELECT * FROM read_parquet('{any_part}', hive_partitioning = false)"
            ).fetchall()
        ]
        assert "source" not in columns
        assert "month" not in columns
        assert "record_hash" not in columns and "first_run_id" not in columns

    def test_files_are_readable_without_this_package(
        self, store: HealthStore, tmp_path: Path
    ) -> None:
        export_parquet(store, tmp_path)
        glob = tmp_path / "daily_recovery" / "*" / "*" / "*.parquet"
        count = duckdb.execute(
            f"SELECT count(*) FROM read_parquet('{glob}', hive_partitioning = true)"
        ).fetchone()
        assert count == (store.counts()["daily_recovery"],)

    def test_a_month_is_the_attributed_local_day_not_the_utc_instant(self, tmp_path: Path) -> None:
        # Woke on 1 Feb local time, 23:30 on 31 Jan UTC: belongs to February.
        from datetime import datetime, timedelta, timezone

        from health_pipeline.schema import SleepSession

        tz = timezone(timedelta(hours=9))
        night = SleepSession(
            source=Source.WHOOP,
            source_id="s1",
            start=datetime(2026, 2, 1, 1, 0, tzinfo=tz),
            end=datetime(2026, 2, 1, 8, 30, tzinfo=tz),
            is_nap=False,
            time_in_bed_s=27000,
        )
        with HealthStore() as store:
            store.load([night], label="x")
            export_parquet(store, tmp_path)
        names = [p.parent.name for p in parts(tmp_path)]
        assert names == ["month=2026-02"]


class TestRoundTrip:
    def test_everything_survives(self, store: HealthStore, tmp_path: Path) -> None:
        export_parquet(store, tmp_path)
        assert as_dict(read_parquet(tmp_path)) == as_dict(store.read())

    @pytest.mark.parametrize("compression", ["zstd", "snappy", "gzip", "uncompressed"])
    def test_every_compression_round_trips(
        self, store: HealthStore, tmp_path: Path, compression: str
    ) -> None:
        export_parquet(store, tmp_path, compression=compression)
        assert as_dict(read_parquet(tmp_path)) == as_dict(store.read())

    def test_unknown_compression_is_rejected(self, store: HealthStore, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="compression"):
            export_parquet(store, tmp_path, compression="lz5")

    def test_filters_match_the_store(self, store: HealthStore, tmp_path: Path) -> None:
        export_parquet(store, tmp_path)
        start, end = date(2026, 1, 20), date(2026, 2, 10)
        for sources in (None, [Source.WHOOP], ["oura", "apple_health"]):
            got = read_parquet(tmp_path, sources=sources, start=start, end=end)
            want = store.read(sources=sources, start=start, end=end)
            assert as_dict(got) == as_dict(want)
        assert len(read_parquet(tmp_path, sources=[Source.WHOOP], start=start, end=end)) > 0

    def test_empty_store_exports_an_empty_manifest(self, tmp_path: Path) -> None:
        with HealthStore() as empty:
            result = export_parquet(empty, tmp_path)
        assert (result.written, result.skipped) == (0, 0)
        assert read_manifest(tmp_path)["tables"] == {}
        assert len(read_parquet(tmp_path)) == 0


class TestIncremental:
    def test_second_export_writes_nothing(self, store: HealthStore, tmp_path: Path) -> None:
        first = export_parquet(store, tmp_path)
        before = {p: p.stat().st_mtime_ns for p in parts(tmp_path)}
        second = export_parquet(store, tmp_path)
        assert (second.written, second.rows_written) == (0, 0)
        assert second.skipped == first.written
        assert before == {p: p.stat().st_mtime_ns for p in parts(tmp_path)}

    def test_only_the_changed_partition_is_rewritten(
        self, store: HealthStore, tmp_path: Path
    ) -> None:
        export_parquet(store, tmp_path)
        rescored = store.read(sources=[Source.WHOOP], start=date(2026, 2, 1)).recovery[0]
        rescored = dataclasses.replace(rescored, readiness_score=1.0)
        store.load([rescored], label="rescore")
        result = export_parquet(store, tmp_path)
        assert result.written == 1
        assert result.skipped > 0
        assert as_dict(read_parquet(tmp_path)) == as_dict(store.read())
        got = read_parquet(tmp_path, start=rescored.day, end=rescored.day)
        assert 1.0 in [r.readiness_score for r in got.recovery]

    def test_a_new_month_adds_a_partition(self, store: HealthStore, tmp_path: Path) -> None:
        export_parquet(store, tmp_path)
        known = {r.day for r in store.read(sources=[Source.WHOOP]).recovery}
        template = store.read(sources=[Source.WHOOP]).recovery[0]
        store.load([dataclasses.replace(template, day=date(2026, 6, 3))], label="later")
        assert date(2026, 6, 3) not in known
        result = export_parquet(store, tmp_path)
        assert result.written == 1
        assert (tmp_path / "daily_recovery" / "source=whoop" / "month=2026-06" / PART_NAME).exists()

    def test_a_deleted_file_is_restored(self, store: HealthStore, tmp_path: Path) -> None:
        export_parquet(store, tmp_path)
        victim = parts(tmp_path)[0]
        victim.unlink()
        result = export_parquet(store, tmp_path)
        assert result.written == 1
        assert victim.exists()

    def test_full_rewrites_everything(self, store: HealthStore, tmp_path: Path) -> None:
        first = export_parquet(store, tmp_path)
        again = export_parquet(store, tmp_path, full=True)
        assert (again.written, again.skipped) == (first.written, 0)

    def test_destinations_are_tracked_independently(
        self, store: HealthStore, tmp_path: Path
    ) -> None:
        a, b = tmp_path / "a", tmp_path / "b"
        export_parquet(store, a)
        assert export_parquet(store, b).written > 0
        assert export_parquet(store, a).written == 0


class TestCrashSafety:
    def test_failed_copy_leaves_no_ledger_row_and_is_retried(
        self, store: HealthStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import health_pipeline.parquet as module

        real = module.os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 3:
                raise OSError("disk full")
            return real(src, dst)

        monkeypatch.setattr(module.os, "replace", flaky)
        with pytest.raises(OSError, match="disk full"):
            export_parquet(store, tmp_path)
        monkeypatch.undo()

        recorded = store.connection.execute("SELECT count(*) FROM export_partitions").fetchone()
        assert recorded == (2,)  # only the two files that were renamed into place
        assert not (tmp_path / MANIFEST).exists()  # the manifest is written last
        export_parquet(store, tmp_path)
        assert as_dict(read_parquet(tmp_path)) == as_dict(store.read())

    def test_stray_temp_files_are_ignored_by_readers(
        self, store: HealthStore, tmp_path: Path
    ) -> None:
        export_parquet(store, tmp_path)
        leftover = parts(tmp_path)[0].with_name(f".{PART_NAME}.tmp")
        leftover.write_bytes(b"garbage")
        assert as_dict(read_parquet(tmp_path)) == as_dict(store.read())


class TestManifest:
    def test_lists_every_partition(self, store: HealthStore, tmp_path: Path) -> None:
        export_parquet(store, tmp_path)
        manifest = read_manifest(tmp_path)
        listed = [p["path"] for entries in manifest["tables"].values() for p in entries]
        assert sorted(listed) == sorted(str(p.relative_to(tmp_path)) for p in parts(tmp_path))
        rows = sum(p["rows"] for entries in manifest["tables"].values() for p in entries)
        assert rows == sum(store.counts().values())
        assert manifest["partitioned_by"] == ["source", "month"]

    def test_not_an_export(self, tmp_path: Path) -> None:
        with pytest.raises(SchemaError, match="not a Parquet export"):
            read_parquet(tmp_path)

    def test_newer_than_this_code(self, store: HealthStore, tmp_path: Path) -> None:
        export_parquet(store, tmp_path)
        path = tmp_path / MANIFEST
        manifest = json.loads(path.read_text())
        manifest["schema_version"] = 99
        path.write_text(json.dumps(manifest))
        with pytest.raises(SchemaError, match="newer than this code"):
            read_parquet(tmp_path)


class TestCli:
    def args(self, tmp_path: Path, *extra: str) -> list[str]:
        return [
            "--whoop", str(SAMPLE_EXPORT_PATH),
            "--oura", str(INPUTS[Source.OURA]),
            "--duckdb", str(tmp_path / "h.duckdb"),
            *extra,
        ]  # fmt: skip

    def test_export_after_load_and_rerun_is_a_no_op(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        out = tmp_path / "pq"
        assert cli(self.args(tmp_path, "--parquet", str(out))) == 0
        assert parts(out)
        caplog.clear()
        with caplog.at_level("INFO"):
            assert cli(self.args(tmp_path, "--parquet", str(out))) == 0
        assert "wrote 0 partitions" in caplog.text
        caplog.clear()
        with caplog.at_level("INFO"):
            assert cli(self.args(tmp_path, "--parquet", str(out), "--parquet-full")) == 0
        assert "0 unchanged" in caplog.text

    def test_parquet_needs_duckdb(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            cli(["--whoop", str(SAMPLE_EXPORT_PATH), "--parquet", str(tmp_path)])

    def test_parquet_full_needs_parquet(self, tmp_path: Path) -> None:
        with pytest.raises(SystemExit):
            cli(self.args(tmp_path, "--parquet-full"))


def test_datasets_of_all_sources_are_exported(store: HealthStore, tmp_path: Path) -> None:
    export_parquet(store, tmp_path)
    sources = {p.parent.parent.name for p in parts(tmp_path)}
    assert sources == {f"source={s.value}" for s in Source}
    assert get_connector(Source.OURA)  # fixture sanity: connectors still resolve
