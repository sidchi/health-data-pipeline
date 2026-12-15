"""The delivery ledger: in-memory semantics and Cloud Storage preconditions."""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest

from whoop_exporter.ledger import (
    Begin,
    GcsDeliveryLedger,
    InMemoryLedger,
)


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------------- in memory


def test_first_claim_acquires_and_second_sees_in_progress() -> None:
    ledger = InMemoryLedger(clock=Clock())
    assert ledger.begin("k") is Begin.ACQUIRED
    assert ledger.begin("k") is Begin.IN_PROGRESS
    assert ledger.begin("other") is Begin.ACQUIRED


def test_completed_deliveries_are_duplicates_forever() -> None:
    clock = Clock()
    ledger = InMemoryLedger(clock=clock, lease_seconds=10)
    ledger.begin("k")
    ledger.complete("k")
    clock.now += 10_000
    assert ledger.begin("k") is Begin.DUPLICATE


def test_release_lets_the_delivery_be_claimed_again() -> None:
    ledger = InMemoryLedger(clock=Clock())
    ledger.begin("k")
    ledger.release("k")
    assert ledger.begin("k") is Begin.ACQUIRED
    ledger.release("never-claimed")  # harmless


def test_expired_lease_can_be_taken_over() -> None:
    clock = Clock()
    ledger = InMemoryLedger(clock=clock, lease_seconds=60)
    ledger.begin("k")
    clock.now += 59
    assert ledger.begin("k") is Begin.IN_PROGRESS
    clock.now += 1
    assert ledger.begin("k") is Begin.ACQUIRED


# ----------------------------------------------------------------- GCS (a fake)


class PreconditionFailedError(Exception):
    code = 412


class NotFoundError(Exception):
    code = 404


class FakeBlob:
    def __init__(self, bucket: FakeBucket, name: str) -> None:
        self._bucket = bucket
        self.name = name
        # Like a real Blob, generation is metadata captured when it was fetched.
        current = bucket.objects.get(name)
        self.generation = current[1] if current else None

    def upload_from_string(
        self,
        data: str,
        content_type: str = "text/plain",
        *,
        if_generation_match: int | None = None,
    ) -> None:
        with self._bucket.lock:
            self._bucket.writes += 1
            current = self._bucket.objects.get(self.name)
            if if_generation_match is not None:
                actual = current[1] if current else 0
                if actual != if_generation_match:
                    raise PreconditionFailedError("conditionNotMet")
            self._bucket.counter += 1
            self._bucket.objects[self.name] = (data, self._bucket.counter)

    def download_as_bytes(self) -> bytes:
        data = self._bucket.objects[self.name][0].encode()
        if hook := self._bucket.after_download:
            self._bucket.after_download = None
            hook()
        return data

    def delete(self) -> None:
        with self._bucket.lock:
            if self.name not in self._bucket.objects:
                raise NotFoundError("no such object")
            del self._bucket.objects[self.name]


class FakeBucket:
    """Enough of ``google.cloud.storage.Bucket`` to honour generation preconditions."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[str, int]] = {}
        self.lock = threading.Lock()
        self.counter = 0
        self.writes = 0
        self.after_download: Any = None  # test hook: runs once, right after a read

    def blob(self, name: str) -> FakeBlob:
        return FakeBlob(self, name)

    def get_blob(self, name: str) -> FakeBlob | None:
        return FakeBlob(self, name) if name in self.objects else None


def _ledger(bucket: FakeBucket, clock: Clock, lease: float = 60) -> GcsDeliveryLedger:
    return GcsDeliveryLedger(bucket, clock=clock, lease_seconds=lease)


def test_gcs_lifecycle_acquire_complete_duplicate() -> None:
    bucket, clock = FakeBucket(), Clock()
    ledger = _ledger(bucket, clock)
    assert ledger.begin("k") is Begin.ACQUIRED
    assert ledger.begin("k") is Begin.IN_PROGRESS
    ledger.complete("k")
    assert ledger.begin("k") is Begin.DUPLICATE
    (name,) = bucket.objects
    assert name == GcsDeliveryLedger.object_name("k")
    assert json.loads(bucket.objects[name][0])["state"] == "done"


def test_gcs_object_names_hide_the_key_and_stay_in_the_prefix() -> None:
    name = GcsDeliveryLedger.object_name("sleep.updated:../../x:trace")
    assert name.startswith("deliveries/") and ".." not in name
    assert len(name) == len("deliveries/") + 64


def test_gcs_objects_never_contain_the_key_or_payload() -> None:
    bucket = FakeBucket()
    _ledger(bucket, Clock()).begin("sleep.updated:5a3b:trace-1")
    stored = next(iter(bucket.objects.values()))[0]
    assert "5a3b" not in stored and "trace-1" not in stored


def test_gcs_release_deletes_and_is_idempotent() -> None:
    bucket = FakeBucket()
    ledger = _ledger(bucket, Clock())
    ledger.begin("k")
    ledger.release("k")
    assert bucket.objects == {}
    ledger.release("k")  # already gone: 404 is swallowed
    assert ledger.begin("k") is Begin.ACQUIRED


def test_gcs_expired_lease_is_taken_over() -> None:
    bucket, clock = FakeBucket(), Clock()
    assert _ledger(bucket, clock).begin("k") is Begin.ACQUIRED
    clock.now += 61
    assert _ledger(bucket, clock).begin("k") is Begin.ACQUIRED


def test_gcs_takeover_loses_to_a_concurrent_takeover() -> None:
    """Two instances see the same expired lease; the generation precondition lets one win."""
    bucket, clock = FakeBucket(), Clock()
    _ledger(bucket, clock).begin("k")
    clock.now += 61

    rival_results: list[Begin] = []
    bucket.after_download = lambda: rival_results.append(_ledger(bucket, clock).begin("k"))

    # We read the expired lease; before our write, a rival takes it over.
    assert _ledger(bucket, clock).begin("k") is Begin.IN_PROGRESS
    assert rival_results == [Begin.ACQUIRED]


def test_gcs_concurrent_begin_has_exactly_one_winner() -> None:
    bucket, clock = FakeBucket(), Clock()
    results: list[Begin] = []
    barrier = threading.Barrier(16)

    def worker() -> None:
        ledger = _ledger(bucket, clock)
        barrier.wait()
        results.append(ledger.begin("same-delivery"))

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(Begin.ACQUIRED) == 1
    assert results.count(Begin.IN_PROGRESS) == 15


def test_gcs_unexpected_errors_propagate() -> None:
    class Broken(FakeBucket):
        def blob(self, name: str) -> Any:
            blob = super().blob(name)

            def boom(*_a: Any, **_k: Any) -> None:
                raise RuntimeError("storage down")

            blob.upload_from_string = boom  # type: ignore[method-assign]
            return blob

    with pytest.raises(RuntimeError, match="storage down"):
        _ledger(Broken(), Clock()).begin("k")


def test_gcs_object_deleted_between_calls_is_retried() -> None:
    """begin() hits 412, but the holder released before we could read it: claim it."""
    bucket, clock = FakeBucket(), Clock()
    ledger = _ledger(bucket, clock)
    ledger.begin("k")
    original_get = bucket.get_blob

    def vanishing(name: str) -> None:
        bucket.objects.pop(name, None)
        bucket.get_blob = original_get  # type: ignore[method-assign]
        return None

    bucket.get_blob = vanishing  # type: ignore[method-assign]
    assert ledger.begin("k") is Begin.ACQUIRED
