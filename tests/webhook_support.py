"""Shared test doubles for the webhook handler (synthetic data only)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from whoop_exporter.retry import RetryPolicy
from whoop_exporter.webhook import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    compute_signature,
)

from .fakes import FakeResponse

SECRET = "test-client-secret"
NO_WAIT = RetryPolicy(max_attempts=2, sleep=lambda _s: None)


def signed_headers(body: bytes, *, at: float, secret: str = SECRET) -> dict[str, str]:
    timestamp = str(int(at * 1000))
    return {
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: compute_signature(secret, timestamp, body),
    }


class FakeRecordApi:
    """Serves single records by path, like WHOOP's ``/v2/activity/sleep/{id}``."""

    def __init__(self, records: dict[str, dict[str, Any]] | None = None) -> None:
        self.records = records or {}
        self.gets: list[str] = []
        self.fail_next: dict[str, list[int]] = {}

    def get(self, url: str, **_kwargs: Any) -> FakeResponse:
        path = urlparse(url).path.removeprefix("/developer")
        self.gets.append(path)
        if codes := self.fail_next.get(path):
            return FakeResponse({"error": "boom"}, codes.pop(0))
        if path in self.records:
            return FakeResponse(dict(self.records[path]))
        return FakeResponse(status_code=404)


class MemorySink:
    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []
        self.fail_next = 0

    def put(self, filename: str, document: dict[str, Any]) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("drive unavailable")
        self.writes.append(filename)
        self.files[filename] = document
