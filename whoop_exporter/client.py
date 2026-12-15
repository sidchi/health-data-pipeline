"""Thin WHOOP developer API client.

Only the endpoints the exporter needs are wrapped. The HTTP session is
injectable so tests can substitute a fake without patching ``requests``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import requests

from .retry import RetryPolicy, call_with_retry
from .summary import build_daily_summary

logger = logging.getLogger(__name__)

API_BASE = "https://api.prod.whoop.com/developer"
PAGE_LIMIT = 25  # WHOOP's maximum page size for collection endpoints.
DEFAULT_TIMEOUT_SECONDS = 30
# Hard stop so a misbehaving next_token can never loop forever.
MAX_PAGES = 500

PROFILE_ENDPOINT = "/v1/user/profile/basic"
BODY_ENDPOINT = "/v1/user/measurement/body"
CYCLE_ENDPOINT = "/v1/cycle"
SLEEP_ENDPOINT = "/v2/activity/sleep"
WORKOUT_ENDPOINT = "/v2/activity/workout"


def sleep_endpoint(sleep_id: Any) -> str:
    return f"{SLEEP_ENDPOINT}/{sleep_id}"


def workout_endpoint(workout_id: Any) -> str:
    return f"{WORKOUT_ENDPOINT}/{workout_id}"


def cycle_endpoint(cycle_id: Any) -> str:
    return f"{CYCLE_ENDPOINT}/{cycle_id}"


def recovery_endpoint(cycle_id: Any) -> str:
    return f"/v2/cycle/{cycle_id}/recovery"


def whoop_timestamp(dt: datetime) -> str:
    """Format a datetime as the UTC ISO-8601 string WHOOP expects (``...Z``)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class WhoopClient:
    """Authenticated client for the WHOOP developer API."""

    def __init__(
        self,
        access_token: str,
        *,
        session: requests.Session | None = None,
        base_url: str = API_BASE,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        retry: RetryPolicy | None = None,
    ) -> None:
        self._session = session or requests.Session()
        self._retry = retry or RetryPolicy()
        self._headers = {"Authorization": f"Bearer {access_token}"}
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def get(self, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self._base_url}{endpoint}"
        resp = call_with_retry(
            lambda: self._session.get(
                url, headers=self._headers, params=params, timeout=self._timeout
            ),
            self._retry,
            describe=f"GET {endpoint}",
        )
        resp.raise_for_status()
        return resp.json()

    def paginate(self, endpoint: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Fetch every record of a collection endpoint between ``start`` and ``end``."""
        params: dict[str, Any] = {
            "start": whoop_timestamp(start),
            "end": whoop_timestamp(end),
            "limit": PAGE_LIMIT,
        }
        records: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            page = self.get(endpoint, params)
            batch = page.get("records") or []
            records.extend(batch)
            next_token = page.get("next_token")
            if not next_token or not batch:
                return records
            params["nextToken"] = next_token
        raise RuntimeError(f"{endpoint}: exceeded {MAX_PAGES} pages; aborting pagination")

    def get_record(self, endpoint: str) -> dict[str, Any] | None:
        """Fetch one record, or ``None`` if WHOOP answers 404 (deleted or never existed).

        Any other failure (after retries) propagates: a webhook handler must
        fail loudly so WHOOP redelivers, not mistake an outage for a deletion.
        """
        try:
            return self.get(endpoint)
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            raise

    def fetch_sleep(self, sleep_id: str) -> dict[str, Any] | None:
        return self.get_record(sleep_endpoint(sleep_id))

    def fetch_workout(self, workout_id: str) -> dict[str, Any] | None:
        return self.get_record(workout_endpoint(workout_id))

    def fetch_recovery_for_sleep(self, sleep_id: str) -> dict[str, Any] | None:
        """Fetch the recovery a ``recovery.*`` webhook refers to.

        The event carries the id of the *sleep* the recovery was scored from, not
        a recovery id: resolve sleep -> cycle, then use the per-cycle endpoint the
        batch export uses, so the record has the same shape (``cycle_id`` and
        ``cycle_start`` added).
        """
        sleep = self.fetch_sleep(sleep_id)
        cycle_id = sleep.get("cycle_id") if sleep else None
        if cycle_id is None:
            return None
        cycle = self.get_record(cycle_endpoint(cycle_id))
        return self.fetch_recovery(cycle) if cycle else None

    def get_optional(self, endpoint: str) -> dict[str, Any]:
        try:
            return self.get(endpoint)
        except requests.RequestException as exc:
            logger.warning("Optional endpoint %s failed: %s", endpoint, exc)
            return {}

    def fetch_recovery(self, cycle: dict[str, Any]) -> dict[str, Any] | None:
        """Fetch the recovery for one cycle, tagged with its cycle id and start time.

        Returns ``None`` when the cycle has no recovery. Recent cycles often have
        none yet (WHOOP answers 404), so a 404 is not an error. Any other failure
        (after retries) propagates: silently dropping a night because of a 503
        would leave a hole that looks like missing data.
        """
        cycle_id = cycle.get("id")
        if cycle_id is None:
            return None
        try:
            rec = self.get(recovery_endpoint(cycle_id))
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 404:
                raise
            logger.info("No recovery for cycle %s: %s", cycle_id, exc)
            return None
        rec["cycle_id"] = cycle_id
        rec["cycle_start"] = cycle.get("start", "")
        return rec

    def fetch_recovery_for_cycles(self, cycles: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fetch recovery per cycle, skipping cycles that have none yet."""
        recoveries = (self.fetch_recovery(cycle) for cycle in cycles)
        return [rec for rec in recoveries if rec is not None]

    def fetch_export(
        self,
        days_back: int,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> dict[str, Any]:
        """Fetch ``days_back`` days of data and assemble the export document."""
        end = now()
        start = end - timedelta(days=days_back)

        profile = self.get_optional(PROFILE_ENDPOINT)
        body = self.get_optional(BODY_ENDPOINT)
        cycles = self.paginate(CYCLE_ENDPOINT, start, end)
        recovery = self.fetch_recovery_for_cycles(cycles)
        sleep = self.paginate(SLEEP_ENDPOINT, start, end)
        workouts = self.paginate(WORKOUT_ENDPOINT, start, end)
        logger.info(
            "Fetched %d cycles, %d recovery, %d sleep, %d workouts",
            len(cycles),
            len(recovery),
            len(sleep),
            len(workouts),
        )

        return {
            "export_date": end.isoformat(),
            "period": {"start": start.isoformat(), "end": end.isoformat(), "days": days_back},
            "profile": profile,
            "body_measurements": body,
            "cycles": cycles,
            "recovery": recovery,
            "sleep": sleep,
            "workouts": workouts,
            "summary": build_daily_summary(cycles, recovery, sleep, workouts),
        }
