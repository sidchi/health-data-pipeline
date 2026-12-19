"""Smoke test for ``tools.bench_parquet`` on a tiny synthetic history."""

from __future__ import annotations

from pathlib import Path

import pytest

from health_pipeline.schema import Source
from tools.bench_parquet import main, run, synthetic_dataset


def test_synthetic_dataset_has_three_sources_with_distinct_keys() -> None:
    dataset = synthetic_dataset(40)
    assert dataset.sources == set(Source)
    keys = [(s.source, s.source_id) for s in dataset.sleep]
    assert len(keys) == len(set(keys)) > 0


def test_run_reports_a_single_partition_rewrite() -> None:
    result = run(days=45, repeat=1)
    assert result["incremental_written"] == 1
    sizes = result["sizes"]
    assert 0 < sizes["Parquet (zstd)"] < sizes["unified JSON"]


def test_writes_a_markdown_report(tmp_path: Path) -> None:
    out = tmp_path / "bench.md"
    assert main(["--days", "45", "--repeat", "1", "--output", str(out)]) == 0
    text = out.read_text()
    assert text.startswith("# Parquet export benchmark")
    assert "re-export, nothing changed" in text


def test_rejects_a_tiny_history() -> None:
    with pytest.raises(SystemExit):
        main(["--days", "5"])
