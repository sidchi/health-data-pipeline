"""Assemble the static demo site from a dashboard build and a pipeline run.

The public demo (GitHub Pages) is the same thing ``docker compose up`` serves,
minus nginx: the React dashboard, the daily view it charts, and the weekly
insight reports. This module puts those together into one directory that any
static host can serve::

    python -m health_pipeline.run --data-dir .site-build          # sample -> DuckDB -> outputs
    (cd dashboard && npm ci && npm run build)                      # dashboard/dist
    python -m tools.build_site --dashboard dashboard/dist \\
        --pipeline .site-build/public --out site \\
        --banner "Synthetic sample data, not a real person."

``tools/build_demo_site.sh`` runs all three steps; the Pages and release
workflows call it, so CI builds exactly what you can build locally.

What it guarantees:

* **Allowlisted inputs.** From the pipeline it copies only ``data/daily.json``,
  ``data/quality.json`` and ``insights/insights-*.{json,md}``. Nothing else under
  the pipeline's data directory (the DuckDB store above all) can reach the site,
  even if a future change writes more files into ``public/``.
* **Browsable reports without a server.** nginx gives ``/insights/`` an
  autoindex; a static host does not, so this writes ``insights/index.html`` and
  an HTML page per report, rendered from the same Markdown the job writes.
* **Deterministic.** Report order and markup depend only on the inputs, so an
  unchanged sample deploys an unchanged site.
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

DAILY = Path("data") / "daily.json"
QUALITY = Path("data") / "quality.json"
INSIGHTS = Path("insights")
REPORT_GLOB = "insights-*"
REPORT_SUFFIXES = (".json", ".md")
DISCLAIMER = "Trend summaries compared with the wearer's own recent baseline. Not medical advice."


class SiteError(Exception):
    """The inputs cannot produce a site (missing build, missing data, unsafe output dir)."""


# --------------------------------------------------------------------------- markdown


_BOLD = re.compile(r"\*\*(.+?)\*\*")
_ITALIC = re.compile(r"(?<![\w*])_(.+?)_(?![\w*])")
_ALIGN_ROW = re.compile(r"^\|(\s*:?-{3,}:?\s*\|)+$")


def _inline(text: str) -> str:
    escaped = html.escape(text, quote=False)
    escaped = _BOLD.sub(r"<strong>\1</strong>", escaped)
    return _ITALIC.sub(r"<em>\1</em>", escaped)


def _cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


def _table(rows: list[str]) -> str:
    header, align, *body = rows
    numeric = [c.endswith(":") for c in _cells(align)]

    def cell(tag: str, i: int, text: str) -> str:
        cls = ' class="num"' if i < len(numeric) and numeric[i] else ""
        return f"<{tag}{cls}>{_inline(text)}</{tag}>"

    head = "".join(cell("th", i, c) for i, c in enumerate(_cells(header)))
    out = [f"<table>\n<thead><tr>{head}</tr></thead>\n<tbody>"]
    for row in body:
        out.append("<tr>" + "".join(cell("td", i, c) for i, c in enumerate(_cells(row))) + "</tr>")
    out.append("</tbody>\n</table>")
    return "\n".join(out)


def markdown_to_html(markdown: str) -> str:
    """Render the Markdown subset the insights job writes: headings, paragraphs,
    pipe tables, ``**bold**`` and ``_italic_``.

    Deliberately small rather than a general Markdown library: the input comes
    from :func:`health_pipeline.insights.render.to_markdown`, a test pins that
    every construct it emits is converted, and all text is HTML-escaped first.
    """
    blocks: list[str] = []
    for chunk in re.split(r"\n\s*\n", markdown.strip()):
        lines = [line.rstrip() for line in chunk.splitlines() if line.strip()]
        if not lines:
            continue
        if len(lines) == 1 and (m := re.match(r"^(#{1,6})\s+(.*)$", lines[0])):
            level = len(m.group(1))
            blocks.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
        elif (
            len(lines) >= 2
            and all(line.startswith("|") for line in lines)
            and _ALIGN_ROW.match(lines[1].replace(" ", ""))
        ):
            blocks.append(_table(lines))
        else:
            blocks.append(f"<p>{_inline(' '.join(lines))}</p>")
    return "\n".join(blocks) + "\n"


# --------------------------------------------------------------------------- pages

_STYLE = """
:root{color-scheme:light;--page:#f9f9f7;--surface:#fcfcfb;--text:#0b0b0b;--muted:#52514e;
--border:rgba(11,11,11,.1);--accent:#2a78d6;--critical:#d03b3b;
font-family:system-ui,-apple-system,"Segoe UI",sans-serif;line-height:1.5;
font-variant-numeric:tabular-nums}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0d0d0d;--surface:#1a1a19;
--text:#f0efec;--muted:#c3c2b7;--border:rgba(255,255,255,.1);--accent:#3987e5;--critical:#e66767}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--text)}
main{max-width:960px;margin:0 auto;padding:24px 16px 48px}
a{color:var(--accent)}
nav{font-size:.9rem;margin-bottom:16px}
.banner{background:var(--surface);border:1px solid var(--border);border-radius:8px;
padding:8px 12px;font-weight:600}
.muted{color:var(--muted)}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;margin:12px 0;background:var(--surface)}
th,td{border-bottom:1px solid var(--border);padding:6px 10px;text-align:left;white-space:nowrap}
th.num,td.num{text-align:right}
.signal{color:var(--critical);font-weight:600}
""".strip()


def _page(title: str, body: str, *, banner: str | None, home: str, disclaimer: bool = True) -> str:
    banner_html = f'<p class="banner">{html.escape(banner)}</p>\n' if banner else ""
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n<style>\n{_STYLE}\n</style>\n</head>\n<body>\n"
        f'<main>\n<nav><a href="{home}">← Dashboard</a></nav>\n{banner_html}{body}'
        + (f'<p class="muted"><small>{html.escape(DISCLAIMER)}</small></p>\n' if disclaimer else "")
        + "</main>\n"
        "</body>\n</html>\n"
    )


@dataclass(frozen=True, slots=True)
class Report:
    """One weekly report as listed on the index page."""

    stem: str
    week: str
    source: str
    start: date
    end: date
    days_with_data: int
    complete: bool
    anomalies: int
    illness_days: tuple[date, ...]

    @classmethod
    def load(cls, path: Path) -> Report:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                stem=path.stem,
                week=doc["week"],
                source=doc["source"],
                start=date.fromisoformat(doc["start"]),
                end=date.fromisoformat(doc["end"]),
                days_with_data=int(doc["days_with_data"]),
                complete=bool(doc["complete"]),
                anomalies=len(doc.get("anomalies") or []),
                illness_days=tuple(
                    date.fromisoformat(d) for d in doc.get("illness_signal_days") or []
                ),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise SiteError(f"{path}: not an insights report ({exc})") from exc


def _index(reports: Sequence[Report], *, banner: str | None) -> str:
    if not reports:
        body = "<h1>Weekly insights</h1>\n<p>No weekly reports yet.</p>\n"
        return _page("Weekly insights", body, banner=banner, home="../")
    rows = []
    for r in reports:
        signal = (
            '<span class="signal">' + ", ".join(f"{d:%a %d %b}" for d in r.illness_days) + "</span>"
            if r.illness_days
            else "—"
        )
        days = f"{r.days_with_data}/7" + ("" if r.complete else " (partial)")
        rows.append(
            "<tr>"
            f'<td><a href="{r.stem}.html">{html.escape(r.week)}</a></td>'
            f"<td>{html.escape(r.source)}</td>"
            f"<td>{r.start:%d %b} &ndash; {r.end:%d %b %Y}</td>"
            f'<td class="num">{days}</td>'
            f'<td class="num">{r.anomalies}</td>'
            f"<td>{signal}</td>"
            f'<td><a href="{r.stem}.md">md</a> · <a href="{r.stem}.json">json</a></td>'
            "</tr>"
        )
    body = (
        "<h1>Weekly insights</h1>\n"
        '<p class="muted">One report per source and ISO week, newest first. Flags compare each '
        "day with the median and MAD of the previous 28 days; a possible illness signal needs "
        "two or more physiological markers out of range on the same day.</p>\n"
        '<div class="scroll"><table>\n<thead><tr><th>Week</th><th>Source</th><th>Dates</th>'
        '<th class="num">Days</th><th class="num">Flags</th><th>Possible illness signal</th>'
        "<th>Raw</th></tr></thead>\n<tbody>\n" + "\n".join(rows) + "\n</tbody>\n</table></div>\n"
    )
    return _page("Weekly insights", body, banner=banner, home="../")


def _report_page(report: Report, markdown: str, *, banner: str | None) -> str:
    rendered = markdown_to_html(markdown)
    # Wide tables scroll inside the page instead of widening it on a phone.
    rendered = rendered.replace("<table>", '<div class="scroll"><table>').replace(
        "</table>", "</table></div>"
    )
    links = (
        f'<p class="muted"><a href="./">All weeks</a> · <a href="{report.stem}.md">Markdown</a> · '
        f'<a href="{report.stem}.json">JSON</a></p>\n'
    )
    title = f"Weekly insights — {report.week} · {report.source}"
    # The report ends with its own disclaimer; do not repeat it in the footer.
    return _page(title, links + rendered, banner=banner, home="../", disclaimer=False)


# --------------------------------------------------------------------------- build


@dataclass(frozen=True, slots=True)
class SiteResult:
    out: Path
    reports: list[Report]
    files: int


def _prepare_out(out: Path, *, force: bool) -> None:
    if out.exists():
        if not out.is_dir():
            raise SiteError(f"{out} exists and is not a directory")
        if any(out.iterdir()):
            if not force:
                raise SiteError(f"{out} is not empty (pass --force to replace it)")
            if (out / ".git").exists() or (out / "pyproject.toml").exists():
                raise SiteError(f"refusing to delete {out}: it looks like a source tree")
            shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)


def build_site(
    dashboard: Path,
    pipeline: Path,
    out: Path,
    *,
    banner: str | None = None,
    force: bool = False,
) -> SiteResult:
    """Write the demo site to ``out``; see the module docstring for what goes in."""
    dashboard, pipeline, out = Path(dashboard), Path(pipeline), Path(out)
    if not (dashboard / "index.html").is_file():
        raise SiteError(f"{dashboard} has no index.html: run `npm run build` in dashboard/ first")
    daily = pipeline / DAILY
    if not daily.is_file():
        raise SiteError(f"{daily} not found: run `python -m health_pipeline.run` first")
    if out.resolve() in (dashboard.resolve(), pipeline.resolve()):
        raise SiteError("--out must differ from the inputs")

    _prepare_out(out, force=force)
    shutil.copytree(dashboard, out, dirs_exist_ok=True)
    (out / DAILY).parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(daily, out / DAILY)  # the pipeline's view replaces the bundled sample
    # The bundled report describes the bundled sample, so it must never outlive it.
    (out / QUALITY).unlink(missing_ok=True)
    if (pipeline / QUALITY).is_file():
        shutil.copyfile(pipeline / QUALITY, out / QUALITY)

    insights_out = out / INSIGHTS
    insights_out.mkdir(parents=True, exist_ok=True)
    reports: list[Report] = []
    insights_in = pipeline / INSIGHTS
    for path in sorted(insights_in.glob(f"{REPORT_GLOB}.json")) if insights_in.is_dir() else []:
        md = path.with_suffix(".md")
        if not md.is_file():
            raise SiteError(f"{md} is missing (every report has a .json and a .md)")
        report = Report.load(path)
        reports.append(report)
        for src in (path, md):
            shutil.copyfile(src, insights_out / src.name)
        page = _report_page(report, md.read_text(encoding="utf-8"), banner=banner)
        (insights_out / f"{report.stem}.html").write_text(page, encoding="utf-8")

    reports.sort(key=lambda r: (r.start, r.source), reverse=True)
    (insights_out / "index.html").write_text(_index(reports, banner=banner), encoding="utf-8")
    # GitHub Pages runs Jekyll by default, which drops files starting with "_".
    (out / ".nojekyll").write_text("", encoding="utf-8")

    files = sum(1 for p in out.rglob("*") if p.is_file())
    return SiteResult(out=out, reports=reports, files=files)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.build_site",
        description="Combine the dashboard build and a pipeline run into a static site.",
    )
    parser.add_argument("--dashboard", type=Path, required=True, help="dashboard build (dist/)")
    parser.add_argument(
        "--pipeline", type=Path, required=True,
        help="the pipeline's public/ directory (data/daily.json, insights/)",
    )  # fmt: skip
    parser.add_argument("--out", type=Path, required=True, help="output directory")
    parser.add_argument("--banner", help="notice shown at the top of the report pages")
    parser.add_argument("--force", action="store_true", help="replace a non-empty --out")
    args = parser.parse_args(argv)
    try:
        result = build_site(
            args.dashboard, args.pipeline, args.out, banner=args.banner, force=args.force
        )
    except SiteError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"site: {result.files} files, {len(result.reports)} weekly reports -> {result.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
