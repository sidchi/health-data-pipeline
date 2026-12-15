"""WHOOP webhook receiver: verify, de-duplicate, fetch only what changed.

WHOOP pushes a small notification when a recovery, sleep or workout is created,
re-scored or deleted. The notification carries no health data, only the record
id, so the handler:

1. verifies the HMAC signature over the *raw* body (rejecting stale timestamps),
2. parses the event and ignores types it does not handle (answering 2xx so
   WHOOP does not retry them),
3. claims the delivery in a ledger so retries and duplicates do nothing,
4. fetches that one record from the API and writes it to the sink
   (a tombstone for ``*.deleted``),
5. marks the delivery done, or releases the claim and answers 5xx so WHOOP
   redelivers.

Because the handler always writes the record's *current* state, deliveries that
arrive late or out of order converge on the same result.

The signing scheme follows WHOOP's public webhook documentation: the signature
is ``base64(HMAC-SHA256(client_secret, timestamp + body))`` in
``X-WHOOP-Signature``, with the millisecond timestamp in
``X-WHOOP-Signature-Timestamp``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from .client import WhoopClient
from .ledger import Begin, DeliveryLedger

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-WHOOP-Signature"
TIMESTAMP_HEADER = "X-WHOOP-Signature-Timestamp"
DEFAULT_TOLERANCE_SECONDS = 300
MAX_BODY_BYTES = 64 * 1024

RESOURCES = ("recovery", "sleep", "workout")
ACTIONS = ("updated", "deleted")
# Ids are UUIDs (v2) or integers; anything else never reaches a file name or an API path.
_SAFE_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


class SignatureError(ValueError):
    """The delivery is not provably from WHOOP (or is too old to trust)."""


class PayloadError(ValueError):
    """The body is not a well-formed webhook event."""


def compute_signature(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(
        secret.encode("utf-8"), timestamp.encode("utf-8") + body, hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def _timestamp_seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise SignatureError("timestamp header is not a number") from exc
    # WHOOP sends epoch milliseconds; tolerate seconds too.
    return value / 1000 if value > 1e11 else value


def verify_signature(
    secret: str,
    *,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    now: float | None = None,
    tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS,
) -> None:
    """Raise :class:`SignatureError` unless the delivery is authentic and fresh.

    The signature is checked before the timestamp's age so a forged request
    learns nothing from the error, and in constant time.
    """
    if not secret:
        raise SignatureError("no signing secret configured")
    if not timestamp or not signature:
        raise SignatureError("missing signature headers")
    expected = compute_signature(secret, timestamp, body)
    if not hmac.compare_digest(expected.encode("ascii"), signature.strip().encode("utf-8")):
        raise SignatureError("signature mismatch")
    now = time.time() if now is None else now
    if abs(now - _timestamp_seconds(timestamp)) > tolerance_seconds:
        raise SignatureError("timestamp outside the tolerance window (possible replay)")


@dataclass(frozen=True)
class WebhookEvent:
    type: str  # e.g. "sleep.updated"
    resource: str  # recovery | sleep | workout
    action: str  # updated | deleted
    id: str
    user_id: str | None
    trace_id: str | None

    @property
    def is_deleted(self) -> bool:
        return self.action == "deleted"


def parse_event(body: bytes) -> WebhookEvent | None:
    """Parse a delivery. ``None`` means a well-formed event of a type we do not handle.

    Raises:
        PayloadError: not JSON, not an object, or missing/invalid ``type`` or ``id``.
    """
    if len(body) > MAX_BODY_BYTES:
        raise PayloadError("body too large")
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PayloadError("body is not valid JSON") from exc
    if not isinstance(data, dict):
        raise PayloadError("body must be a JSON object")
    event_type, record_id = data.get("type"), data.get("id")
    if not isinstance(event_type, str) or not event_type:
        raise PayloadError("missing event type")
    if isinstance(record_id, bool) or not isinstance(record_id, str | int):
        raise PayloadError("missing record id")
    record_id = str(record_id)
    if not _SAFE_ID.match(record_id):
        raise PayloadError("record id has unexpected characters")
    resource, _, action = event_type.partition(".")
    if resource not in RESOURCES or action not in ACTIONS:
        return None
    user_id, trace_id = data.get("user_id"), data.get("trace_id")
    return WebhookEvent(
        type=event_type,
        resource=resource,
        action=action,
        id=record_id,
        user_id=None if user_id is None else str(user_id),
        trace_id=trace_id if isinstance(trace_id, str) and trace_id else None,
    )


def delivery_key(event: WebhookEvent, body: bytes) -> str:
    """Identity of one delivery, shared by every retry of it.

    ``trace_id`` is unique per event, so a genuine second ``updated`` for the
    same record (a re-score) is *not* mistaken for a retry. Without one, fall
    back to the body's digest.
    """
    return f"{event.type}:{event.id}:{event.trace_id or hashlib.sha256(body).hexdigest()}"


def record_filename(resource: str, record_id: str) -> str:
    return f"WhoopRecord-{resource}-{record_id}.json"


class RecordSink(Protocol):
    def put(self, filename: str, document: dict[str, Any]) -> None: ...


class DriveRecordSink:
    """Writes one JSON file per record into the Drive folder (replaced in place)."""

    def __init__(self, service: Any, folder_id: str) -> None:
        self._service = service
        self._folder_id = folder_id

    def put(self, filename: str, document: dict[str, Any]) -> None:
        from .drive import serialize_export, upsert_json

        upsert_json(self._service, self._folder_id, filename, serialize_export(document))


@dataclass(frozen=True)
class WebhookResponse:
    status: int
    message: str


Fetcher = Callable[[WhoopClient, str], dict[str, Any] | None]
_FETCHERS: dict[str, Fetcher] = {
    "recovery": lambda client, record_id: client.fetch_recovery_for_sleep(record_id),
    "sleep": lambda client, record_id: client.fetch_sleep(record_id),
    "workout": lambda client, record_id: client.fetch_workout(record_id),
}


class WebhookHandler:
    """Framework-free request handler; ``main.whoop_webhook`` adapts it to Flask.

    Collaborators come from factories so that an unauthenticated request never
    creates a Cloud Storage, Drive or WHOOP client (or refreshes the token).
    """

    def __init__(
        self,
        *,
        secret: str,
        ledger_factory: Callable[[], DeliveryLedger],
        sink_factory: Callable[[], RecordSink],
        client_factory: Callable[[], WhoopClient],
        tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._secret = secret
        self._ledger_factory = ledger_factory
        self._sink_factory = sink_factory
        self._client_factory = client_factory
        self._tolerance = tolerance_seconds
        self._clock = clock

    def handle(self, method: str, headers: Mapping[str, str], body: bytes) -> WebhookResponse:
        if method != "POST":
            return WebhookResponse(405, "POST only")
        lowered = {name.lower(): value for name, value in headers.items()}  # HTTP names are
        try:  # case-insensitive; a plain dict is not
            verify_signature(
                self._secret,
                timestamp=lowered.get(TIMESTAMP_HEADER.lower()),
                signature=lowered.get(SIGNATURE_HEADER.lower()),
                body=body,
                now=self._clock(),
                tolerance_seconds=self._tolerance,
            )
        except SignatureError as exc:
            logger.warning("Rejected webhook: %s", exc)
            return WebhookResponse(401, "invalid signature")
        try:
            event = parse_event(body)
        except PayloadError as exc:
            logger.warning("Rejected webhook payload: %s", exc)
            return WebhookResponse(400, f"bad payload: {exc}")
        if event is None:
            logger.info("Ignoring unsupported webhook event type")
            return WebhookResponse(200, "ignored: unsupported event type")
        return self._process(event, body)

    def _process(self, event: WebhookEvent, body: bytes) -> WebhookResponse:
        key = delivery_key(event, body)
        ledger = self._ledger_factory()
        claim = ledger.begin(key)
        if claim is Begin.DUPLICATE:
            logger.info("Duplicate delivery of %s %s", event.type, event.id)
            return WebhookResponse(200, "duplicate: already processed")
        if claim is Begin.IN_PROGRESS:
            # 5xx so WHOOP redelivers if the claimant turns out to have died.
            return WebhookResponse(503, "delivery is being processed; retry later")
        try:
            outcome = self._apply(event)
        except Exception:
            ledger.release(key)
            logger.exception("Failed to process %s %s; released", event.type, event.id)
            return WebhookResponse(500, "processing failed; will be retried")
        ledger.complete(key)
        logger.info("Processed %s %s: %s", event.type, event.id, outcome)
        return WebhookResponse(200, outcome)

    def _apply(self, event: WebhookEvent) -> str:
        sink = self._sink_factory()
        filename = record_filename(event.resource, event.id)
        now = datetime.fromtimestamp(self._clock(), UTC).isoformat()
        base = {
            "resource": event.resource,
            "id": event.id,
            "event_type": event.type,
            "trace_id": event.trace_id,
        }
        if event.is_deleted:
            sink.put(filename, {**base, "deleted": True, "deleted_at": now})
            return "recorded deletion"
        record = _FETCHERS[event.resource](self._client_factory(), event.id)
        if record is None:
            # Deleted since the notification; the matching *.deleted event will
            # write the tombstone, and writing nothing here cannot resurrect it.
            return "record no longer exists; nothing written"
        sink.put(filename, {**base, "deleted": False, "fetched_at": now, "record": record})
        return "stored record"
