"""End-to-end smoke test of the Docker Compose stack (run by CI's ``compose`` job).

Expects the stack to be up already (``docker compose up --build --detach``) and
checks what a person opening http://localhost:8080 would rely on::

    python -m tools.compose_smoke [--url http://127.0.0.1:8080]

1. the dashboard becomes healthy and the one-shot pipeline exited 0;
2. ``/data/daily.json`` is the pipeline's output (DuckDB round trip) and equals
   the daily view committed for the dashboard; the weekly report for the
   sample's illness week equals ``sample_data/insights/``;
3. the DuckDB store is not reachable over HTTP;
4. re-running the pipeline skips the already-loaded sample and publishes the
   same bytes again (idempotence across container runs).

Only the standard library is used, so CI needs no extra dependencies.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMITTED_DAILY = REPO_ROOT / "dashboard" / "public" / "data" / "daily.json"
COMMITTED_QUALITY = COMMITTED_DAILY.with_name("quality.json")
SAMPLE_REPORT = REPO_ROOT / "sample_data" / "insights" / "insights-2026-W04-whoop"


class SmokeError(AssertionError):
    pass


def _get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _compose(*args: str) -> str:
    cmd = ["docker", "compose", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def wait_healthy(base: str, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            if _get(f"{base}/healthz")[0] == 200:
                return
        except OSError:
            pass  # not listening yet
        if time.monotonic() > deadline:
            raise SmokeError(f"{base}/healthz not healthy after {timeout_s:.0f}s")
        time.sleep(1)


def check_pipeline_exited_cleanly() -> None:
    container = _compose("ps", "--all", "--quiet", "pipeline").strip()
    if not container:
        raise SmokeError("no pipeline container found")
    inspect = ["docker", "inspect", "--format", "{{.State.ExitCode}}", container]
    code = subprocess.run(inspect, check=True, capture_output=True, text=True).stdout.strip()
    if code != "0":
        raise SmokeError(f"pipeline exited with {code}")


def check_outputs(base: str) -> bytes:
    status, body = _get(f"{base}/")
    if status != 200 or b'<div id="root">' not in body:
        raise SmokeError(f"GET / -> {status}, not the dashboard")

    status, daily = _get(f"{base}/data/daily.json")
    if status != 200:
        raise SmokeError(f"GET /data/daily.json -> {status}")
    # Compared as JSON values: the store keeps metrics as DOUBLE, so an integral
    # reading comes back as 69.0 where the export had 69. The numbers are equal.
    if json.loads(daily) != json.loads(COMMITTED_DAILY.read_text(encoding="utf-8")):
        raise SmokeError("served daily.json differs from dashboard/public/data/daily.json")

    status, quality = _get(f"{base}/data/quality.json")
    if status != 200 or json.loads(quality) != json.loads(
        COMMITTED_QUALITY.read_text(encoding="utf-8")
    ):
        raise SmokeError(f"GET /data/quality.json -> {status}, differs from the committed report")

    for suffix in (".md", ".json"):
        name = SAMPLE_REPORT.with_suffix(suffix).name
        status, report = _get(f"{base}/insights/{name}")
        expected = SAMPLE_REPORT.with_suffix(suffix).read_bytes()
        if status != 200 or report != expected:
            raise SmokeError(f"GET /insights/{name} -> {status}, differs from sample_data/insights")

    for path in ("/health.duckdb", "/data/../health.duckdb", "/insights/../health.duckdb"):
        status, _ = _get(f"{base}{path}")
        if status != 404:
            raise SmokeError(f"GET {path} -> {status}; the store must not be served")
    return daily


def check_rerun_is_idempotent(base: str, before: bytes) -> None:
    proc = subprocess.run(
        ["docker", "compose", "run", "--rm", "--no-deps", "pipeline"],
        check=True, capture_output=True, text=True,
    )  # fmt: skip
    log = proc.stdout + proc.stderr
    if "skipped (already loaded" not in log:
        raise SmokeError(f"re-run did not skip the loaded sample:\n{log}")
    status, after = _get(f"{base}/data/daily.json")
    if status != 200 or after != before:
        raise SmokeError("daily.json changed after an identical re-run")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.compose_smoke")
    parser.add_argument("--url", default="http://127.0.0.1:8080", help="dashboard base URL")
    parser.add_argument("--timeout", type=float, default=120, help="seconds to wait for health")
    args = parser.parse_args(argv)
    base = args.url.rstrip("/")
    steps = [
        ("dashboard healthy", lambda: wait_healthy(base, args.timeout)),
        ("pipeline exited 0", check_pipeline_exited_cleanly),
    ]
    try:
        for name, step in steps:
            step()
            print(f"ok   {name}")
        daily = check_outputs(base)
        print("ok   dashboard, daily view and insights served; store not exposed")
        check_rerun_is_idempotent(base, daily)
        print("ok   re-run skipped the loaded sample and republished identical output")
    except (SmokeError, subprocess.CalledProcessError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
