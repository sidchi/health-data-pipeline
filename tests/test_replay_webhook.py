"""tools/replay_webhook.py against a real local HTTP server running the handler."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from tools import replay_webhook

from .test_webhook import SLEEP_ID, World
from .webhook_support import SECRET


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, World]]:
    world = World()
    world.now = time.time()
    world.handler._clock = time.time
    world.ledger._clock = time.time

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            response = world.handler.handle("POST", dict(self.headers.items()), body)
            data = response.message.encode()
            self.send_response(response.status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args: Any) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}", world
    finally:
        httpd.shutdown()
        httpd.server_close()


def _run(url: str, *extra: str) -> int:
    return replay_webhook.main(
        ["--url", url, "--type", "sleep.updated", "--id", SLEEP_ID, *extra],
        env={"WHOOP_CLIENT_SECRET": SECRET},
    )


def test_repeated_delivery_is_processed_once(
    server: tuple[str, World], capsys: pytest.CaptureFixture[str]
) -> None:
    url, world = server
    assert _run(url, "--repeat", "3", "--trace-id", "replay-1") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == "#1: HTTP 200 stored record"
    assert lines[1:] == [
        "#2: HTTP 200 duplicate: already processed",
        "#3: HTTP 200 duplicate: already processed",
    ]
    assert len(world.api.gets) == 1 and len(world.sink.writes) == 1


def test_old_signed_request_is_rejected(
    server: tuple[str, World], capsys: pytest.CaptureFixture[str]
) -> None:
    url, world = server
    assert _run(url, "--age", "3600") == 1
    assert "HTTP 401" in capsys.readouterr().out
    assert world.api.gets == []


def test_wrong_secret_is_rejected(server: tuple[str, World]) -> None:
    url, _ = server
    code = replay_webhook.main(
        ["--url", url, "--id", SLEEP_ID], env={"WHOOP_CLIENT_SECRET": "not-the-secret"}
    )
    assert code == 1


def test_missing_secret_and_bad_repeat_are_usage_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert replay_webhook.main(["--url", "http://x", "--id", "1"], env={}) == 2
    assert "WHOOP_CLIENT_SECRET" in capsys.readouterr().err
    assert (
        replay_webhook.main(
            ["--url", "http://x", "--id", "1", "--repeat", "0"], env={"WHOOP_CLIENT_SECRET": "s"}
        )
        == 2
    )


def test_non_http_urls_are_refused() -> None:
    with pytest.raises(ValueError, match="http"):
        replay_webhook.send("file:///etc/passwd", b"{}", {})
