"""Retry policy: Retry-After handling, jittered backoff, what is and is not retried."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import requests

from whoop_exporter.client import WhoopClient
from whoop_exporter.retry import (
    RetryExhaustedError,
    RetryPolicy,
    call_with_retry,
    parse_retry_after,
)

from .fakes import FakeResponse, FakeSession
from .whoop_api import FakeWhoopApi

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


class Sleeper:
    def __init__(self) -> None:
        self.delays: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def policy(sleeper: Sleeper, **kwargs) -> RetryPolicy:
    defaults = {"sleep": sleeper, "rng": lambda: 1.0, "clock": lambda: NOW}
    return RetryPolicy(**{**defaults, **kwargs})


# ------------------------------------------------------------ Retry-After


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("7", 7.0),
        ("  2.5 ", 2.5),
        ("0", 0.0),
        ("-5", 0.0),
        ("Thu, 15 Jan 2026 12:00:30 GMT", 30.0),
        ("Thu, 15 Jan 2026 11:00:00 GMT", 0.0),  # date in the past: retry now
        ("soon", None),
        ("nan", None),
        ("inf", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_retry_after(header, expected):
    assert parse_retry_after(header, now=NOW) == expected


# ---------------------------------------------------------------- backoff


def test_backoff_is_full_jitter_capped_at_max_delay():
    p = policy(Sleeper(), base_delay=1.0, max_delay=10.0, rng=lambda: 1.0)
    assert [p.backoff(n) for n in range(6)] == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0]
    assert policy(Sleeper(), rng=lambda: 0.0).backoff(3) == 0.0
    assert policy(Sleeper(), base_delay=2.0, rng=lambda: 0.25).backoff(1) == 1.0


def test_retry_after_beats_backoff_but_is_capped():
    p = policy(Sleeper(), base_delay=1.0, max_delay=30.0)
    assert p.delay_for(0, {"Retry-After": "12"}) == 12.0
    assert p.delay_for(0, {"Retry-After": "3600"}) == 30.0  # never sleep an hour
    assert p.delay_for(2, {"Retry-After": "garbage"}) == 4.0  # falls back to backoff
    assert p.delay_for(2, None) == 4.0


@pytest.mark.parametrize("kwargs", [{"max_attempts": 0}, {"base_delay": -1.0}, {"max_delay": -1.0}])
def test_policy_rejects_nonsense(kwargs):
    with pytest.raises(ValueError, match="must be"):
        RetryPolicy(**kwargs)


# ------------------------------------------------------- call_with_retry


def scripted_send(*responses):
    queue = list(responses)
    calls = []

    def send():
        calls.append(1)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return send, calls


def test_success_is_returned_without_sleeping():
    sleeper = Sleeper()
    send, calls = scripted_send(FakeResponse({"ok": True}))
    assert call_with_retry(send, policy(sleeper)).json() == {"ok": True}
    assert len(calls) == 1
    assert sleeper.delays == []


def test_429_waits_for_retry_after_then_succeeds():
    sleeper = Sleeper()
    send, calls = scripted_send(
        FakeResponse(status_code=429, headers={"Retry-After": "7"}), FakeResponse({"ok": 1})
    )
    assert call_with_retry(send, policy(sleeper)).status_code == 200
    assert sleeper.delays == [7.0]
    assert len(calls) == 2


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_uses_exponential_backoff(status):
    sleeper = Sleeper()
    send, _ = scripted_send(
        FakeResponse(status_code=status),
        FakeResponse(status_code=status),
        FakeResponse({"ok": 1}),
    )
    assert call_with_retry(send, policy(sleeper, base_delay=1.0)).status_code == 200
    assert sleeper.delays == [1.0, 2.0]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_client_errors_are_not_retried(status):
    sleeper = Sleeper()
    send, calls = scripted_send(FakeResponse(status_code=status))
    assert call_with_retry(send, policy(sleeper)).status_code == status
    assert len(calls) == 1
    assert sleeper.delays == []


def test_last_retryable_response_is_returned_when_attempts_run_out():
    sleeper = Sleeper()
    send, calls = scripted_send(*[FakeResponse(status_code=503) for _ in range(3)])
    assert call_with_retry(send, policy(sleeper, max_attempts=3)).status_code == 503
    assert len(calls) == 3
    assert len(sleeper.delays) == 2  # no pointless sleep after the final attempt


@pytest.mark.parametrize("error", [requests.ConnectionError("reset"), requests.Timeout("slow")])
def test_connection_errors_are_retried(error):
    sleeper = Sleeper()
    send, calls = scripted_send(error, FakeResponse({"ok": 1}))
    assert call_with_retry(send, policy(sleeper)).status_code == 200
    assert len(calls) == 2
    assert len(sleeper.delays) == 1


def test_persistent_connection_error_raises_with_cause():
    send, calls = scripted_send(*[requests.ConnectionError("down") for _ in range(3)])
    with pytest.raises(RetryExhaustedError, match="after 3 attempts") as info:
        call_with_retry(send, policy(Sleeper(), max_attempts=3), describe="GET /x")
    assert isinstance(info.value.__cause__, requests.ConnectionError)
    assert len(calls) == 3


def test_other_exceptions_are_not_swallowed():
    send, calls = scripted_send(ValueError("bug"))
    with pytest.raises(ValueError, match="bug"):
        call_with_retry(send, policy(Sleeper()))
    assert len(calls) == 1


# ------------------------------------------------------- through the client


def test_client_retries_429_and_503_against_the_fake_api():
    api = FakeWhoopApi()
    api.scripted["/v1/cycle"] = [
        FakeResponse({"error": "slow down"}, 429, {"Retry-After": "4"}),
        FakeResponse({"error": "busy"}, 503),
    ]
    sleeper = Sleeper()
    client = WhoopClient(api.access_token, session=api, retry=policy(sleeper, base_delay=1.0))
    records = client.paginate("/v1/cycle", datetime(2026, 1, 1, tzinfo=UTC), NOW)
    assert records  # fixture data arrived once the failures were exhausted
    assert sleeper.delays == [4.0, 2.0]
    assert len(api.pages_served("/v1/cycle")) == 3


def test_pagination_resumes_the_same_page_after_a_retry():
    pages = iter(
        [
            FakeResponse({"records": [{"id": 1}], "next_token": "t1"}),
            FakeResponse(status_code=503),
            FakeResponse({"records": [{"id": 2}]}),
        ]
    )
    seen_tokens = []

    def route(_url, params):
        seen_tokens.append(params.get("nextToken"))
        return next(pages)

    client = WhoopClient("tok", session=FakeSession({"/v1/cycle": route}), retry=policy(Sleeper()))
    assert [r["id"] for r in client.paginate("/v1/cycle", NOW, NOW)] == [1, 2]
    assert seen_tokens == [None, "t1", "t1"]  # the retry re-asked for page two, not page one


def test_recovery_503_is_not_mistaken_for_no_recovery():
    session = FakeSession({"/v2/cycle/9/recovery": FakeResponse(status_code=503)})
    client = WhoopClient("tok", session=session, retry=policy(Sleeper(), max_attempts=2))
    with pytest.raises(requests.HTTPError, match="503"):
        client.fetch_recovery({"id": 9})
    assert len(session.calls) == 2


def test_recovery_404_is_no_recovery():
    session = FakeSession({"/v2/cycle/9/recovery": FakeResponse(status_code=404)})
    client = WhoopClient("tok", session=session, retry=policy(Sleeper()))
    assert client.fetch_recovery({"id": 9}) is None
    assert len(session.calls) == 1
