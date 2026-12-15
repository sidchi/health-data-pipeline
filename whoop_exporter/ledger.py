"""Delivery ledger: at-most-once processing of webhook deliveries.

WHOOP delivers webhooks at least once, and retries any delivery that was not
answered with a 2xx. The handler therefore has to recognise a delivery it has
already handled (or is handling right now on another instance) without losing
one whose processing crashed.

A ledger entry has two states:

* ``processing``: claimed with a *lease*. If the claimant crashes, the lease
  expires and a later delivery may take over.
* ``done``: finished; further deliveries are acknowledged and ignored.

``begin`` is the only racy step, so the Cloud Storage implementation makes it
atomic with object *generation preconditions* (create-if-absent, and
replace-only-this-generation for taking over an expired lease). No lock service
or database is needed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from enum import Enum
from typing import Any, Protocol

logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 120
OBJECT_PREFIX = "deliveries/"

_PROCESSING = "processing"
_DONE = "done"


class Begin(Enum):
    ACQUIRED = "acquired"  # this caller now owns the delivery and must complete or release it
    DUPLICATE = "duplicate"  # already processed
    IN_PROGRESS = "in_progress"  # another caller holds a live lease


class DeliveryLedger(Protocol):
    def begin(self, key: str) -> Begin: ...

    def complete(self, key: str) -> None: ...

    def release(self, key: str) -> None: ...


class InMemoryLedger:
    """Process-local ledger for tests and local runs. Not safe across instances."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self._clock = clock
        self._lease = lease_seconds
        self._entries: dict[str, tuple[str, float]] = {}

    def begin(self, key: str) -> Begin:
        state, at = self._entries.get(key, ("", 0.0))
        now = self._clock()
        if state == _DONE:
            return Begin.DUPLICATE
        if state == _PROCESSING and now - at < self._lease:
            return Begin.IN_PROGRESS
        self._entries[key] = (_PROCESSING, now)
        return Begin.ACQUIRED

    def complete(self, key: str) -> None:
        self._entries[key] = (_DONE, self._clock())

    def release(self, key: str) -> None:
        self._entries.pop(key, None)


def _http_status(exc: Exception) -> int | None:
    """HTTP status of a google-api-core exception (``code``), without importing it."""
    code = getattr(exc, "code", None)
    return code if isinstance(code, int) else None


class GcsDeliveryLedger:
    """Ledger stored as one small object per delivery in a Cloud Storage bucket.

    Objects hold only a state and a timestamp, never the payload. Give the
    bucket a lifecycle rule (Terraform sets 7 days, longer than WHOOP retries).
    """

    def __init__(
        self,
        bucket: Any,
        *,
        clock: Callable[[], float] = time.time,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self._bucket = bucket
        self._clock = clock
        self._lease = lease_seconds

    @staticmethod
    def object_name(key: str) -> str:
        return OBJECT_PREFIX + hashlib.sha256(key.encode("utf-8")).hexdigest()

    def _payload(self, state: str) -> str:
        return json.dumps({"state": state, "at": self._clock()})

    def begin(self, key: str) -> Begin:
        name = self.object_name(key)
        for _ in range(3):  # a concurrent release() can delete the object between our calls
            try:
                self._bucket.blob(name).upload_from_string(
                    self._payload(_PROCESSING),
                    content_type="application/json",
                    if_generation_match=0,
                )
                return Begin.ACQUIRED
            except Exception as exc:
                if _http_status(exc) != 412:
                    raise
            existing = self._bucket.get_blob(name)
            if existing is None:
                continue
            entry = json.loads(existing.download_as_bytes())
            if entry.get("state") == _DONE:
                return Begin.DUPLICATE
            if self._clock() - float(entry.get("at", 0)) < self._lease:
                return Begin.IN_PROGRESS
            # Lease expired: the previous claimant died. Take over, but only if
            # nobody else already did (the precondition pins the generation we read).
            try:
                existing.upload_from_string(
                    self._payload(_PROCESSING),
                    content_type="application/json",
                    if_generation_match=existing.generation,
                )
            except Exception as exc:
                if _http_status(exc) != 412:
                    raise
                return Begin.IN_PROGRESS
            logger.warning("Took over an expired lease for delivery %s", name)
            return Begin.ACQUIRED
        return Begin.IN_PROGRESS

    def complete(self, key: str) -> None:
        self._bucket.blob(self.object_name(key)).upload_from_string(
            self._payload(_DONE), content_type="application/json"
        )

    def release(self, key: str) -> None:
        try:
            self._bucket.blob(self.object_name(key)).delete()
        except Exception as exc:
            if _http_status(exc) != 404:
                raise
