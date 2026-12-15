"""Retry policy for the WHOOP API: honour ``Retry-After``, back off with jitter.

Only failures that are worth repeating are retried:

* **429 Too Many Requests** — the server tells us when to come back via
  ``Retry-After`` (delta-seconds or an HTTP date); that always wins over our own
  backoff, up to :attr:`RetryPolicy.max_delay`.
* **500, 502, 503, 504** — transient server trouble.
* **Connection errors and timeouts** — the request may never have arrived.

Everything else (400, 401, 403, 404, ...) is returned to the caller untouched:
retrying a revoked token or a missing recovery only wastes quota.

All GETs this client makes are idempotent, so retrying is always safe. Sleeping
and randomness are injected so tests run instantly and deterministically.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import requests

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds to wait per a ``Retry-After`` header, or ``None`` if absent/unparseable.

    Accepts both forms from RFC 9110: delta-seconds (``"120"``) and an HTTP date
    (``"Wed, 21 Oct 2026 07:28:00 GMT"``). A date in the past means "now" (0).
    """
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())
    # float() also accepts "nan" and "inf"; neither is a usable delay.
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return None
    return max(0.0, seconds)


@dataclass(frozen=True)
class RetryPolicy:
    """How hard to try before giving up.

    Backoff is *full jitter*: attempt ``n`` (0-based) sleeps a uniformly random
    time in ``[0, min(max_delay, base_delay * 2**n)]``. Randomising the whole
    interval, rather than adding a little noise to a fixed one, is what keeps
    many clients from retrying in lock-step after a shared outage.
    """

    max_attempts: int = 5
    base_delay: float = 1.0
    max_delay: float = 60.0
    sleep: Callable[[float], None] = field(default=time.sleep, repr=False)
    rng: Callable[[], float] = field(default=random.random, repr=False)
    clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC), repr=False)

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must be >= 0")

    def backoff(self, attempt: int) -> float:
        """Jittered delay before retry number ``attempt + 1`` (``attempt`` is 0-based)."""
        ceiling = min(self.max_delay, self.base_delay * (2**attempt))
        return self.rng() * ceiling

    def delay_for(self, attempt: int, headers: Mapping[str, str] | None = None) -> float:
        """Delay before the next try: the server's ``Retry-After`` if sent, else backoff."""
        advised = parse_retry_after((headers or {}).get("Retry-After"), now=self.clock())
        if advised is not None:
            return min(advised, self.max_delay)
        return self.backoff(attempt)


class RetryExhaustedError(requests.RequestException):
    """Every attempt failed with a retryable error."""


def call_with_retry(
    send: Callable[[], Any],
    policy: RetryPolicy,
    *,
    describe: str = "request",
) -> Any:
    """Call ``send()`` (returning a response) until it succeeds or attempts run out.

    A non-retryable response — success or an error like 404 — is returned as is;
    the caller decides what to do with it. After the final attempt the last
    retryable response is returned too, so the caller's ``raise_for_status`` raises
    the real HTTP error. Only a run of connection errors raises
    :class:`RetryExhaustedError` (chained to the last cause).
    """
    last_error: requests.RequestException | None = None
    for attempt in range(policy.max_attempts):
        final = attempt == policy.max_attempts - 1
        try:
            resp = send()
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error = exc
            if final:
                break
            delay = policy.backoff(attempt)
            logger.warning(
                "%s failed (%s); retry %d/%d in %.1fs",
                describe,
                type(exc).__name__,
                attempt + 1,
                policy.max_attempts - 1,
                delay,
            )
            policy.sleep(delay)
            continue

        if resp.status_code not in RETRYABLE_STATUS or final:
            return resp
        delay = policy.delay_for(attempt, getattr(resp, "headers", None))
        logger.warning(
            "%s returned HTTP %d; retry %d/%d in %.1fs",
            describe,
            resp.status_code,
            attempt + 1,
            policy.max_attempts - 1,
            delay,
        )
        policy.sleep(delay)

    raise RetryExhaustedError(
        f"{describe} failed after {policy.max_attempts} attempts: {last_error}"
    ) from last_error
