"""The static demo site (``tools/build_site.py``): what goes in, what never does."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from tools.build_site import SiteError, build_site, main, markdown_to_html

pytest.importorskip("duckdb")

from health_pipeline.run import run
from health_pipeline.schema import Source

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE = REPO_ROOT / "sample_data" / "whoop_sample_export.json"
SAMPLE_REPORT = REPO_ROOT / "sample_data" / "insights" / "insights-2026-W04-whoop.md"


@pytest.fixture(scope="module")
def pipeline_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One real pipeline run over the synthetic sample (DuckDB, daily view, insights)."""
    data_dir = tmp_path_factory.mktemp("pipeline")
    run(data_dir, [(Source.WHOOP, SAMPLE)])
    return data_dir


@pytest.fixture
def dashboard(tmp_path: Path) -> Path:
    """Stands in for ``dashboard/dist``: an index page, hashed assets, the bundled sample."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "data").mkdir()
    (dist / "index.html").write_text("<!doctype html><title>Health trends</title>")
    (dist / "assets" / "index-abc123.js").write_text("console.log('app')")
    (dist / "data" / "daily.json").write_text('{"bundled": true}')
    (dist / "data" / "quality.json").write_text('{"bundled": true}')
    return dist


def _build(dashboard: Path, pipeline_dir: Path, out: Path, **kwargs: object) -> Path:
    build_site(dashboard, pipeline_dir / "public", out, **kwargs)  # type: ignore[arg-type]
    return out


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


# --------------------------------------------------------------------------- markdown


def test_every_construct_in_a_real_report_is_rendered() -> None:
    out = markdown_to_html(SAMPLE_REPORT.read_text(encoding="utf-8"))

    assert out.startswith("<h1>Weekly insights — 2026-W04 · whoop</h1>")
    assert out.count("<h2>") == 3  # Metrics, Flags, Training
    assert out.count("<table>") == 2
    assert "<strong>Possible illness signal:</strong>" in out
    assert "<em>Trend summary of personal wearable data" in out
    # Nothing of the Markdown syntax is left over.
    assert "**" not in out
    assert not re.search(r"^\s*\|", out, flags=re.MULTILINE)
    assert "---" not in out


def test_numeric_columns_follow_the_alignment_row() -> None:
    out = markdown_to_html("| Metric | Mean |\n| --- | ---: |\n| HRV | 51.2 |")
    assert '<th>Metric</th><th class="num">Mean</th>' in out
    assert '<td>HRV</td><td class="num">51.2</td>' in out


def test_text_is_escaped_before_formatting() -> None:
    out = markdown_to_html("# <script>alert(1)</script>\n\nA & B **<b>**")
    assert "<script>" not in out
    assert "&lt;script&gt;" in out
    assert "A &amp; B <strong>&lt;b&gt;</strong>" in out


def test_underscores_inside_words_are_not_italics() -> None:
    assert markdown_to_html("resting_hr_bpm and hrv_rmssd_ms") == (
        "<p>resting_hr_bpm and hrv_rmssd_ms</p>\n"
    )


def test_a_pipe_paragraph_without_an_alignment_row_stays_a_paragraph() -> None:
    assert markdown_to_html("| not | a table") == "<p>| not | a table</p>\n"


# --------------------------------------------------------------------------- site


def test_site_combines_the_dashboard_and_the_pipeline_output(
    dashboard: Path, pipeline_dir: Path, tmp_path: Path
) -> None:
    site = _build(dashboard, pipeline_dir, tmp_path / "site", banner="Synthetic sample.")

    assert (site / "index.html").read_bytes() == (dashboard / "index.html").read_bytes()
    assert (site / "assets" / "index-abc123.js").is_file()
    # The pipeline's daily view replaces the sample bundled into the build.
    assert (site / "data" / "daily.json").read_bytes() == (
        pipeline_dir / "public" / "data" / "daily.json"
    ).read_bytes()
    assert (site / ".nojekyll").is_file()

    weeks = [f"insights-2026-W0{n}-whoop" for n in (2, 3, 4, 5)]
    for stem in weeks:
        for ext in ("json", "md", "html"):
            assert (site / "insights" / f"{stem}.{ext}").is_file()
    # The illness-week report served on the site is the committed sample report.
    assert (site / "insights" / "insights-2026-W04-whoop.md").read_bytes() == (
        SAMPLE_REPORT.read_bytes()
    )
    page = (site / "insights" / "insights-2026-W04-whoop.html").read_text()
    assert "<title>Weekly insights — 2026-W04 · whoop</title>" in page
    assert '<p class="banner">Synthetic sample.</p>' in page
    assert '<a href="../">← Dashboard</a>' in page
    assert page.count("Not medical advice.") == 1  # the report's own, not repeated


def test_index_lists_reports_newest_first_with_the_illness_signal(
    dashboard: Path, pipeline_dir: Path, tmp_path: Path
) -> None:
    index = _build(dashboard, pipeline_dir, tmp_path / "site") / "insights" / "index.html"
    text = index.read_text()

    order = re.findall(r'href="(insights-2026-W\d\d-whoop)\.html"', text)
    assert order == [f"insights-2026-W0{n}-whoop" for n in (5, 4, 3, 2)]
    row = next(line for line in text.splitlines() if "W04-whoop.html" in line)
    assert '<span class="signal">Wed 21 Jan, Thu 22 Jan, Fri 23 Jan</span>' in row
    assert 'class="banner"' not in text  # no --banner, no banner


def test_nothing_outside_the_allowlist_reaches_the_site(
    dashboard: Path, pipeline_dir: Path, tmp_path: Path
) -> None:
    public = tmp_path / "public"
    shutil.copytree(pipeline_dir / "public", public)
    # Things a careless future change might drop next to the published files.
    shutil.copyfile(pipeline_dir / "health.duckdb", public / "health.duckdb")
    (public / "insights" / "notes.txt").write_text("private")
    (public / "data" / "raw-export.json").write_text("{}")

    site = tmp_path / "site"
    build_site(dashboard, public, site)

    names = set(_tree(site))
    assert not [n for n in names if n.endswith(".duckdb")]
    assert "insights/notes.txt" not in names
    assert "data/raw-export.json" not in names


def test_builds_are_byte_identical(dashboard: Path, pipeline_dir: Path, tmp_path: Path) -> None:
    first = _tree(_build(dashboard, pipeline_dir, tmp_path / "a"))
    second = _tree(_build(dashboard, pipeline_dir, tmp_path / "b"))
    assert first == second


def test_the_quality_report_is_the_pipelines(
    dashboard: Path, pipeline_dir: Path, tmp_path: Path
) -> None:
    site = _build(dashboard, pipeline_dir, tmp_path / "site")
    assert (site / "data" / "quality.json").read_bytes() == (
        pipeline_dir / "public" / "data" / "quality.json"
    ).read_bytes()


def test_a_bundled_quality_report_never_outlives_the_bundled_data(
    dashboard: Path, tmp_path: Path
) -> None:
    public = tmp_path / "public"
    (public / "data").mkdir(parents=True)
    (public / "data" / "daily.json").write_text("{}")
    build_site(dashboard, public, tmp_path / "site")
    assert not (tmp_path / "site" / "data" / "quality.json").exists()


def test_a_pipeline_without_reports_still_gets_an_index(dashboard: Path, tmp_path: Path) -> None:
    public = tmp_path / "public"
    (public / "data").mkdir(parents=True)
    (public / "data" / "daily.json").write_text("{}")

    site = tmp_path / "site"
    build_site(dashboard, public, site)
    assert "No weekly reports yet." in (site / "insights" / "index.html").read_text()


# --------------------------------------------------------------------------- errors


def test_missing_dashboard_build(pipeline_dir: Path, tmp_path: Path) -> None:
    with pytest.raises(SiteError, match="npm run build"):
        build_site(tmp_path / "nope", pipeline_dir / "public", tmp_path / "site")


def test_missing_daily_view(dashboard: Path, tmp_path: Path) -> None:
    with pytest.raises(SiteError, match=r"health_pipeline\.run"):
        build_site(dashboard, tmp_path, tmp_path / "site")


def test_report_without_markdown(dashboard: Path, pipeline_dir: Path, tmp_path: Path) -> None:
    public = tmp_path / "public"
    shutil.copytree(pipeline_dir / "public", public)
    (public / "insights" / "insights-2026-W03-whoop.md").unlink()
    with pytest.raises(SiteError, match=r"W03-whoop\.md is missing"):
        build_site(dashboard, public, tmp_path / "site")


def test_malformed_report(dashboard: Path, pipeline_dir: Path, tmp_path: Path) -> None:
    public = tmp_path / "public"
    shutil.copytree(pipeline_dir / "public", public)
    (public / "insights" / "insights-2026-W03-whoop.json").write_text(json.dumps({"week": 1}))
    with pytest.raises(SiteError, match="not an insights report"):
        build_site(dashboard, public, tmp_path / "site")


def test_a_non_empty_out_dir_needs_force(
    dashboard: Path, pipeline_dir: Path, tmp_path: Path
) -> None:
    out = tmp_path / "site"
    out.mkdir()
    (out / "stale.html").write_text("old")
    with pytest.raises(SiteError, match="--force"):
        build_site(dashboard, pipeline_dir / "public", out)

    build_site(dashboard, pipeline_dir / "public", out, force=True)
    assert not (out / "stale.html").exists()


def test_force_never_deletes_a_source_tree(
    dashboard: Path, pipeline_dir: Path, tmp_path: Path
) -> None:
    out = tmp_path / "checkout"
    out.mkdir()
    (out / "pyproject.toml").write_text("[project]")
    with pytest.raises(SiteError, match="source tree"):
        build_site(dashboard, pipeline_dir / "public", out, force=True)
    assert (out / "pyproject.toml").is_file()


def test_cli(dashboard: Path, pipeline_dir: Path, tmp_path: Path, capsys) -> None:
    out = tmp_path / "site"
    args = ["--dashboard", str(dashboard), "--pipeline", str(pipeline_dir / "public")]
    assert main([*args, "--out", str(out)]) == 0
    assert "4 weekly reports" in capsys.readouterr().out

    assert main([*args, "--out", str(out)]) == 2  # not empty, no --force
    assert "--force" in capsys.readouterr().err
