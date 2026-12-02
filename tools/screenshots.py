"""Regenerate the README screenshots from the demo site.

    tools/build_demo_site.sh                # builds site/ from the synthetic sample
    pip install playwright && playwright install chromium
    python -m tools.screenshots             # writes docs/screenshots/*.png

The site is served from a throwaway local HTTP server and captured with headless
Chromium, so the images show exactly what the demo deploy serves: synthetic
sample data, never a real export. Playwright is not a project dependency; it is
only needed when the UI changes and the screenshots should follow.
"""

from __future__ import annotations

import argparse
import functools
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SITE = REPO_ROOT / "site"
DEFAULT_OUT = REPO_ROOT / "docs" / "screenshots"
#: The illness week of the synthetic sample: the most interesting report to show.
REPORT = "insights/insights-2026-W04-whoop.html"


@dataclass(frozen=True, slots=True)
class Shot:
    name: str
    path: str
    width: int
    height: int
    color_scheme: str = "light"
    full_page: bool = True
    scale: int = 2


SHOTS = (
    Shot("dashboard-light.png", "", 1280, 900),
    Shot("dashboard-dark.png", "", 1280, 900, color_scheme="dark"),
    Shot("dashboard-mobile.png", "", 390, 844, full_page=False),
    Shot("insights-report.png", REPORT, 1024, 900),
)


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@contextmanager
def serve(directory: Path) -> Iterator[str]:
    """Serve ``directory`` on an ephemeral localhost port for the duration of the block."""
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


def capture(site: Path, out: Path, shots: Sequence[Shot] = SHOTS) -> list[Path]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - depends on the local environment
        raise SystemExit(
            "playwright is required: pip install playwright && playwright install chromium"
        ) from exc

    if not (site / "index.html").is_file():
        raise SystemExit(f"{site} has no index.html: run tools/build_demo_site.sh first")
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    with serve(site) as base, sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            for shot in shots:
                page = browser.new_page(
                    viewport={"width": shot.width, "height": shot.height},
                    device_scale_factor=shot.scale,
                    color_scheme=shot.color_scheme,  # type: ignore[arg-type]
                    reduced_motion="reduce",
                )
                page.goto(base + shot.path, wait_until="networkidle")
                if not shot.path:  # the dashboard: wait for the charts, then their animation
                    page.wait_for_selector(".recharts-surface")
                    page.wait_for_timeout(1500)
                target = out / shot.name
                page.screenshot(path=str(target), full_page=shot.full_page)
                page.close()
                written.append(target)
        finally:
            browser.close()
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.screenshots", description=__doc__)
    parser.add_argument("--site", type=Path, default=DEFAULT_SITE, help="built demo site")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to write PNGs")
    args = parser.parse_args(argv)
    for path in capture(args.site, args.out):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
