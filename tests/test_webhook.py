"""Signature verification, event parsing and the webhook handler."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from whoop_exporter.client import WhoopClient
from whoop_exporter.ledger import Begin, InMemoryLedger
from whoop_exporter.webhook import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    PayloadError,
    SignatureError,
    WebhookHandler,
    compute_signature,
    delivery_key,
    parse_event,
    record_filename,
    verify_signature,
)

from .webhook_support import NO_WAIT, SECRET, FakeRecordApi, MemorySink, signed_headers

SLEEP_ID = "5a3b1e00-0000-4000-8000-000000000001"
WORKOUT_ID = "6b4c2f00-0000-4000-8000-000000000009"
NOW = 1_800_000_000.0

# --------------------------------------------------------------------- signature


def _sig(body: bytes, ts: str = "1800000000000", secret: str = SECRET) -> str:
    return compute_signature(secret, ts, body)


def test_signature_is_base64_hmac_of_timestamp_then_body() -> None:
    # Fixed vector (computed independently with openssl) pins the scheme.
    assert compute_signature("k", "1700000000000", b'{"a":1}') == (
        "VghfPrV0AuBDqE2b4Nh/ENgojIoyCVBZqyQJYWQDus4="
    )


def test_valid_signature_passes() -> None:
    body = b'{"type":"sleep.updated"}'
    verify_signature(SECRET, timestamp="1800000000000", signature=_sig(body), body=body, now=NOW)


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda b, t, s: (b + b" ", t, s), "mismatch"),  # body tampered
        (lambda b, t, s: (b, "1800000000001", s), "mismatch"),  # timestamp tampered
        (lambda b, t, s: (b, t, s[:-2] + "AA"), "mismatch"),
        (lambda b, t, s: (b, t, ""), "missing"),
        (lambda b, t, s: (b, "", s), "missing"),
        (lambda b, t, s: (b, None, s), "missing"),
        (lambda b, t, s: (b, t, None), "missing"),
    ],
)
def test_forged_or_incomplete_deliveries_are_rejected(mutate: Any, reason: str) -> None:
    body = b'{"type":"sleep.updated"}'
    body, ts, sig = mutate(body, "1800000000000", _sig(body))
    with pytest.raises(SignatureError, match=reason):
        verify_signature(SECRET, timestamp=ts, signature=sig, body=body, now=NOW)


def test_wrong_secret_is_rejected() -> None:
    body = b"{}"
    with pytest.raises(SignatureError, match="mismatch"):
        verify_signature(
            SECRET,
            timestamp="1800000000000",
            signature=_sig(body, secret="other"),
            body=body,
            now=NOW,
        )


def test_empty_secret_never_authenticates() -> None:
    body = b"{}"
    sig = compute_signature("", "1800000000000", body)
    with pytest.raises(SignatureError, match="no signing secret"):
        verify_signature("", timestamp="1800000000000", signature=sig, body=body, now=NOW)


@pytest.mark.parametrize("skew", [-301, 301, 3600])
def test_stale_or_future_timestamps_are_rejected_even_when_correctly_signed(skew: int) -> None:
    body = b"{}"
    ts = str(int((NOW + skew) * 1000))
    with pytest.raises(SignatureError, match="replay"):
        verify_signature(
            SECRET,
            timestamp=ts,
            signature=compute_signature(SECRET, ts, body),
            body=body,
            now=NOW,
        )


def test_timestamp_within_tolerance_and_in_seconds_is_accepted() -> None:
    body = b"{}"
    ts = str(int(NOW) - 299)  # seconds rather than milliseconds
    verify_signature(
        SECRET, timestamp=ts, signature=compute_signature(SECRET, ts, body), body=body, now=NOW
    )


def test_non_numeric_timestamp_is_rejected() -> None:
    body = b"{}"
    ts = "yesterday"
    with pytest.raises(SignatureError, match="not a number"):
        verify_signature(
            SECRET, timestamp=ts, signature=compute_signature(SECRET, ts, body), body=body
        )


# ------------------------------------------------------------------------ parsing


def _body(**fields: Any) -> bytes:
    return json.dumps(
        {"user_id": 10000001, "id": SLEEP_ID, "type": "sleep.updated", **fields}
    ).encode()


def test_parse_event_extracts_fields() -> None:
    event = parse_event(_body(trace_id="abc"))
    assert event is not None
    assert (event.type, event.resource, event.action) == ("sleep.updated", "sleep", "updated")
    assert (event.id, event.user_id, event.trace_id) == (SLEEP_ID, "10000001", "abc")
    assert not event.is_deleted


def test_integer_ids_are_accepted_as_strings() -> None:
    event = parse_event(_body(id=12345, type="workout.deleted"))
    assert event is not None and event.id == "12345" and event.is_deleted


@pytest.mark.parametrize("event_type", ["user.updated", "sleep.created", "recovery", "x.y.z", ""])
def test_unsupported_event_types_parse_to_none_or_error(event_type: str) -> None:
    if event_type == "":
        with pytest.raises(PayloadError):
            parse_event(_body(type=event_type))
    else:
        assert parse_event(_body(type=event_type)) is None


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"\xff\xfe",
        b"[]",
        b'"sleep.updated"',
        b'{"type":"sleep.updated"}',  # no id
        b'{"type":"sleep.updated","id":true}',
        b'{"type":"sleep.updated","id":"../../etc/passwd"}',
        b'{"type":"sleep.updated","id":"a b"}',
        b'{"type":"sleep.updated","id":"' + b"a" * 65 + b'"}',
        b'{"id":"1"}',
        b"{" + b" " * 70_000 + b"}",
    ],
)
def test_malformed_payloads_raise(body: bytes) -> None:
    with pytest.raises(PayloadError):
        parse_event(body)


def test_delivery_key_is_stable_per_trace_and_distinct_across_traces() -> None:
    a = parse_event(_body(trace_id="t1"))
    b = parse_event(_body(trace_id="t2"))
    assert a and b
    assert delivery_key(a, b"x") == delivery_key(a, b"y")  # trace id wins over body
    assert delivery_key(a, b"x") != delivery_key(b, b"x")  # a re-score is a new delivery


def test_delivery_key_falls_back_to_body_digest_without_trace_id() -> None:
    event = parse_event(_body())
    assert event
    assert delivery_key(event, b"x") == delivery_key(event, b"x")
    assert delivery_key(event, b"x") != delivery_key(event, b"y")


def test_record_filename() -> None:
    assert record_filename("sleep", "abc-1") == "WhoopRecord-sleep-abc-1.json"


# ------------------------------------------------------------------------ handler


class World:
    """A handler wired to fakes, with counters for what the factories created."""

    def __init__(self, records: dict[str, dict[str, Any]] | None = None) -> None:
        self.now = NOW
        self.api = FakeRecordApi(
            records
            if records is not None
            else {
                f"/v2/activity/sleep/{SLEEP_ID}": {
                    "id": SLEEP_ID,
                    "cycle_id": 1002,
                    "score_state": "SCORED",
                },
                f"/v2/activity/workout/{WORKOUT_ID}": {"id": WORKOUT_ID, "sport_id": 1},
                "/v1/cycle/1002": {"id": 1002, "start": "2026-01-10T22:00:00.000Z"},
                "/v2/cycle/1002/recovery": {"cycle_id": 1002, "score": {"recovery_score": 71}},
            }
        )
        self.sink = MemorySink()
        self.ledger = InMemoryLedger(clock=lambda: self.now)
        self.created: dict[str, int] = {"ledger": 0, "sink": 0, "client": 0}
        self.handler = WebhookHandler(
            secret=SECRET,
            ledger_factory=lambda: self._make("ledger", self.ledger),
            sink_factory=lambda: self._make("sink", self.sink),
            client_factory=lambda: self._make(
                "client",
                WhoopClient("tok", session=self.api, retry=NO_WAIT),  # type: ignore[arg-type]
            ),
            clock=lambda: self.now,
        )

    def _make(self, name: str, obj: Any) -> Any:
        self.created[name] += 1
        return obj

    def deliver(self, body: bytes, *, signed_at: float | None = None, method: str = "POST"):
        headers = signed_headers(body, at=self.now if signed_at is None else signed_at)
        return self.handler.handle(method, headers, body)

    def send(self, event_type: str, record_id: str, trace_id: str | None = "t-1", **kw: Any):
        fields: dict[str, Any] = {"type": event_type, "id": record_id, "user_id": 1}
        if trace_id:
            fields["trace_id"] = trace_id
        return self.deliver(json.dumps(fields).encode(), **kw)


def test_non_post_is_405() -> None:
    world = World()
    assert world.deliver(b"{}", method="GET").status == 405


def test_unauthenticated_requests_create_no_clients_and_touch_nothing() -> None:
    world = World()
    body = _body(trace_id="t")
    for headers in ({}, {TIMESTAMP_HEADER: "1", SIGNATURE_HEADER: "bad"}):
        assert world.handler.handle("POST", headers, body).status == 401
    assert world.deliver(body, signed_at=NOW - 3600).status == 401
    assert world.created == {"ledger": 0, "sink": 0, "client": 0}
    assert world.api.gets == []


def test_bad_payload_is_400_and_ignored_type_is_200_without_side_effects() -> None:
    world = World()
    assert world.deliver(b"not json").status == 400
    ignored = world.send("user.updated", "1")
    assert (ignored.status, ignored.message) == (200, "ignored: unsupported event type")
    assert world.created == {"ledger": 0, "sink": 0, "client": 0}


def test_sleep_update_fetches_only_that_record() -> None:
    world = World()
    response = world.send("sleep.updated", SLEEP_ID)
    assert (response.status, response.message) == (200, "stored record")
    assert world.api.gets == [f"/v2/activity/sleep/{SLEEP_ID}"]
    doc = world.sink.files[f"WhoopRecord-sleep-{SLEEP_ID}.json"]
    assert doc["record"]["score_state"] == "SCORED"
    assert (doc["deleted"], doc["event_type"], doc["trace_id"]) == (False, "sleep.updated", "t-1")
    assert doc["fetched_at"].startswith("2027-01-15")


def test_workout_update_is_fetched_by_id() -> None:
    world = World()
    assert world.send("workout.updated", WORKOUT_ID).status == 200
    assert world.api.gets == [f"/v2/activity/workout/{WORKOUT_ID}"]
    assert world.sink.files[f"WhoopRecord-workout-{WORKOUT_ID}.json"]["record"]["sport_id"] == 1


def test_recovery_event_resolves_sleep_then_cycle_then_recovery() -> None:
    world = World()
    assert world.send("recovery.updated", SLEEP_ID).status == 200
    assert world.api.gets == [
        f"/v2/activity/sleep/{SLEEP_ID}",
        "/v1/cycle/1002",
        "/v2/cycle/1002/recovery",
    ]
    record = world.sink.files[f"WhoopRecord-recovery-{SLEEP_ID}.json"]["record"]
    assert record["cycle_id"] == 1002
    assert record["cycle_start"] == "2026-01-10T22:00:00.000Z"
    assert record["score"]["recovery_score"] == 71


def test_deletion_writes_a_tombstone_without_calling_the_api() -> None:
    world = World()
    response = world.send("workout.deleted", WORKOUT_ID)
    assert (response.status, response.message) == (200, "recorded deletion")
    assert world.api.gets == [] and world.created["client"] == 0
    doc = world.sink.files[f"WhoopRecord-workout-{WORKOUT_ID}.json"]
    assert doc["deleted"] is True and "record" not in doc and doc["deleted_at"]


def test_update_for_a_vanished_record_writes_nothing_and_is_acknowledged() -> None:
    world = World(records={})
    response = world.send("sleep.updated", SLEEP_ID)
    assert (response.status, response.message) == (
        200,
        "record no longer exists; nothing written",
    )
    assert world.sink.writes == []


def test_duplicate_delivery_is_acknowledged_without_refetching() -> None:
    world = World()
    assert world.send("sleep.updated", SLEEP_ID, "t-1").message == "stored record"
    again = world.send("sleep.updated", SLEEP_ID, "t-1")
    assert (again.status, again.message) == (200, "duplicate: already processed")
    assert len(world.api.gets) == 1 and len(world.sink.writes) == 1


def test_a_rescore_with_a_new_trace_id_is_processed_again() -> None:
    world = World()
    world.send("sleep.updated", SLEEP_ID, "t-1")
    world.api.records[f"/v2/activity/sleep/{SLEEP_ID}"]["score_state"] = "RESCORED"
    assert world.send("sleep.updated", SLEEP_ID, "t-2").message == "stored record"
    doc = world.sink.files[f"WhoopRecord-sleep-{SLEEP_ID}.json"]
    assert (doc["record"]["score_state"], doc["trace_id"]) == ("RESCORED", "t-2")


def test_events_without_trace_id_dedupe_on_identical_bodies() -> None:
    world = World()
    assert world.send("sleep.updated", SLEEP_ID, None).message == "stored record"
    assert world.send("sleep.updated", SLEEP_ID, None).message.startswith("duplicate")


def test_api_failure_releases_the_claim_so_the_redelivery_succeeds() -> None:
    world = World()
    path = f"/v2/activity/sleep/{SLEEP_ID}"
    world.api.fail_next[path] = [503, 503]  # exhausts the two-attempt policy
    failed = world.send("sleep.updated", SLEEP_ID)
    assert failed.status == 500 and world.sink.writes == []
    retried = world.send("sleep.updated", SLEEP_ID)
    assert (retried.status, retried.message) == (200, "stored record")


def test_sink_failure_releases_the_claim_so_the_redelivery_succeeds() -> None:
    world = World()
    world.sink.fail_next = 1
    assert world.send("sleep.updated", SLEEP_ID).status == 500
    assert world.send("sleep.updated", SLEEP_ID).status == 200
    assert len(world.sink.writes) == 1


def test_a_live_claim_on_another_instance_gets_503_so_whoop_retries() -> None:
    world = World()
    event = parse_event(_body(trace_id="t-1"))
    assert event
    body = json.dumps(
        {"type": "sleep.updated", "id": SLEEP_ID, "user_id": 1, "trace_id": "t-1"}
    ).encode()
    assert world.ledger.begin(delivery_key(event, body)) is Begin.ACQUIRED  # someone else
    response = world.deliver(body)
    assert response.status == 503 and world.api.gets == []


def test_a_crashed_claimant_is_taken_over_after_the_lease() -> None:
    world = World()
    body = json.dumps(
        {"type": "sleep.updated", "id": SLEEP_ID, "user_id": 1, "trace_id": "t-1"}
    ).encode()
    event = parse_event(body)
    assert event
    world.ledger.begin(delivery_key(event, body))
    world.now += 121
    assert world.deliver(body).status == 200


def test_late_update_cannot_resurrect_a_deleted_record() -> None:
    world = World()
    world.send("workout.updated", WORKOUT_ID, "t-1")
    del world.api.records[f"/v2/activity/workout/{WORKOUT_ID}"]
    world.send("workout.deleted", WORKOUT_ID, "t-2")
    late = world.send("workout.updated", WORKOUT_ID, "t-3")
    assert late.message == "record no longer exists; nothing written"
    assert world.sink.files[f"WhoopRecord-workout-{WORKOUT_ID}.json"]["deleted"] is True


# -------------------------------------------------------------------- replay log

REPLAY = json.loads(
    (Path(__file__).parent / "fixtures" / "webhooks" / "replay.json").read_text(encoding="utf-8")
)


def test_replaying_a_recorded_delivery_log() -> None:
    world = World()
    start = NOW
    for step in REPLAY["deliveries"]:
        world.now = start + step["at"]
        body = json.dumps(
            {
                "type": step["type"],
                "id": step["id"],
                "user_id": 1,
                "trace_id": step["trace_id"],
            }
        ).encode()
        signed_at = start + step.get("signed_at", step["at"])
        response = world.deliver(body, signed_at=signed_at)
        assert [response.status, response.message] == step["expect"], step
        if step["type"] == "workout.updated" and step["trace_id"] == "t-3":
            # The workout later disappears from the API, as in the real sequence.
            del world.api.records[f"/v2/activity/workout/{WORKOUT_ID}"]

    for filename, expected in REPLAY["expected_files"].items():
        doc = world.sink.files[filename]
        assert {k: doc[k] for k in expected} == expected, filename
    assert set(world.sink.files) == set(REPLAY["expected_files"])

    gets: dict[str, int] = {}
    for path in world.api.gets:
        gets[path] = gets.get(path, 0) + 1
    for path, count in REPLAY["expected_api_gets"].items():
        assert gets[path] == count, path


def test_header_names_are_case_insensitive_for_plain_dicts() -> None:
    world = World()
    body = _body(trace_id="case")
    headers = {k.lower(): v for k, v in signed_headers(body, at=world.now).items()}
    assert world.handler.handle("POST", headers, body).status == 200
