"""Incremental, resumable sync: high-water marks, overlap and recovery from partial failure."""

from __future__ import annotations

import json
import shutil
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import requests

from whoop_exporter.client import CYCLE_ENDPOINT, SLEEP_ENDPOINT, WhoopClient
from whoop_exporter.retry import RetryPolicy
from whoop_exporter.sync import (
    COLLECTIONS,
    STATE_VERSION,
    StateError,
    SyncState,
    plan_windows,
    sync_export,
)

from .whoop_api import FIXTURE_DIR, FakeWhoopApi

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
INITIAL_DAYS = 5  # window 2026-01-10T12:00Z .. 2026-01-15T12:00Z: cycles 1002-1006
OVERLAP = timedelta(days=3)
NO_RETRY = RetryPolicy(max_attempts=1)


@pytest.fixture
def api(tmp_path) -> FakeWhoopApi:
    """A fake API over a private copy of the fixtures, so tests may edit the data."""
    data = tmp_path / "api-data"
    shutil.copytree(FIXTURE_DIR, data)
    return FakeWhoopApi(data_dir=data)


@pytest.fixture
def state_path(tmp_path) -> Path:
    return tmp_path / "state" / "sync.json"


def make_client(api: FakeWhoopApi) -> WhoopClient:
    return WhoopClient(api.access_token, session=api, retry=NO_RETRY)


def run(api, state_path, *, at=NOW, **kwargs):
    kwargs.setdefault("initial_days", INITIAL_DAYS)
    kwargs.setdefault("overlap", OVERLAP)
    return sync_export(make_client(api), state_path, now=lambda: at, **kwargs)


def requested_starts(api: FakeWhoopApi, path: str) -> list[str]:
    return [r.params["start"] for r in api.pages_served(path) if "nextToken" not in r.params]


def ids(records):
    return [r["id"] for r in records]


# ------------------------------------------------------------- first run


def test_first_run_matches_a_plain_export_of_the_same_window(api, state_path):
    result = run(api, state_path)
    plain = make_client(api).fetch_export(INITIAL_DAYS, now=lambda: NOW)

    assert not result.resumed
    for key in ("cycles", "recovery", "sleep", "workouts", "summary", "profile"):
        assert result.export[key] == plain[key], key
    assert result.export["period"]["days"] == INITIAL_DAYS
    assert ids(result.export["cycles"]) == [1006, 1005, 1004, 1003, 1002]


def test_first_run_commits_the_high_water_mark_and_drops_staged_data(api, state_path):
    run(api, state_path)
    saved = json.loads(state_path.read_text())
    assert saved["version"] == STATE_VERSION
    assert saved["run"] is None  # no health records left behind
    assert set(saved["high_water"]) == set(COLLECTIONS)
    assert all(v == NOW.isoformat() for v in saved["high_water"].values())
    assert "records" not in state_path.read_text()


def test_state_file_is_private_and_written_atomically(api, state_path):
    run(api, state_path)
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert [p.name for p in state_path.parent.iterdir()] == [state_path.name]  # no temp files


# ------------------------------------------------------------ later runs


def test_next_run_starts_at_the_mark_minus_the_overlap(api, state_path):
    run(api, state_path)
    api.requests.clear()
    later = NOW + timedelta(days=1)
    run(api, state_path, at=later)

    expected = (NOW - OVERLAP).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for endpoint in (CYCLE_ENDPOINT, SLEEP_ENDPOINT):
        assert requested_starts(api, endpoint) == [expected]
    assert json.loads(state_path.read_text())["high_water"]["cycles"] == later.isoformat()


def test_second_run_fetches_less_than_a_full_refetch(api, state_path):
    first = run(api, state_path)
    second = run(api, state_path, at=NOW + timedelta(hours=2), overlap=timedelta(days=1))
    assert len(second.export["cycles"]) < len(first.export["cycles"])
    assert second.export["period"]["days"] == 1


def test_overlap_picks_up_records_whoop_rescored_after_the_fact(api, state_path):
    run(api, state_path)

    cycles_file = api.data_dir / "cycles.json"
    doc = json.loads(cycles_file.read_text())
    target = next(c for c in doc["records"] if c["id"] == 1005)  # inside the 3-day overlap
    target["score"]["strain"] = 19.9
    cycles_file.write_text(json.dumps(doc))

    result = run(api, state_path, at=NOW + timedelta(days=1))
    rescored = next(c for c in result.export["cycles"] if c["id"] == 1005)
    assert rescored["score"]["strain"] == 19.9


def test_a_record_older_than_the_overlap_is_not_refetched(api, state_path):
    run(api, state_path)
    result = run(api, state_path, at=NOW + timedelta(days=1), overlap=timedelta(hours=6))
    assert 1002 not in ids(result.export["cycles"])


def test_long_idle_gap_backfills_everything_since_the_mark(api, state_path):
    run(api, state_path, at=NOW - timedelta(days=30), initial_days=1)
    result = run(api, state_path, at=NOW, initial_days=1)  # initial_days must not cap the gap
    assert ids(result.export["cycles"]) == [1006, 1005, 1004, 1003, 1002, 1001]
    # Cycles 1002-1006 were all missed while idle: the window reaches back to the mark.
    start, end = result.windows["cycles"]
    assert start == NOW - timedelta(days=30) - OVERLAP
    assert end == NOW


def test_plan_windows_never_starts_after_now():
    state = SyncState(high_water={name: NOW + timedelta(days=1) for name in COLLECTIONS})
    starts = plan_windows(state, NOW, overlap=timedelta(0), initial_days=7)
    assert set(starts.values()) == {NOW}


# ------------------------------------------------------- partial failure


def test_failure_keeps_finished_steps_and_does_not_advance_the_mark(api, state_path):
    api.outages[SLEEP_ENDPOINT] = 503
    with pytest.raises(requests.HTTPError, match="503"):
        run(api, state_path)

    saved = json.loads(state_path.read_text())
    assert saved["high_water"] == {}  # nothing committed: no gap can be hidden
    assert {"profile", "body", "cycles", "recovery"} <= set(saved["run"]["done"])
    assert "sleep" not in saved["run"]["done"]


def test_resume_reuses_finished_steps_and_matches_a_clean_run(api, state_path, tmp_path):
    clean_api = FakeWhoopApi(data_dir=api.data_dir)
    clean = run(clean_api, tmp_path / "clean.json")

    api.outages[SLEEP_ENDPOINT] = 503
    with pytest.raises(requests.HTTPError):
        run(api, state_path)
    cycle_pages_before = len(api.pages_served(CYCLE_ENDPOINT))
    recovery_calls_before = sum("/recovery" in r.path for r in api.requests)

    del api.outages[SLEEP_ENDPOINT]
    # Hours later, within the checkpoint's lifetime: the window must not move.
    resumed = run(api, state_path, at=NOW + timedelta(hours=1))

    assert resumed.resumed
    assert set(resumed.reused_steps) == {"profile", "body", "cycles", "recovery"}
    assert len(api.pages_served(CYCLE_ENDPOINT)) == cycle_pages_before  # not refetched
    assert sum("/recovery" in r.path for r in api.requests) == recovery_calls_before
    assert resumed.export == clean.export  # same window, same data
    assert json.loads(state_path.read_text())["high_water"]["sleep"] == NOW.isoformat()


def test_failure_midway_through_recovery_resumes_with_only_the_rest(api, state_path):
    api.outages["/v2/cycle/1004/recovery"] = 503
    with pytest.raises(requests.HTTPError, match="503"):
        run(api, state_path)

    staged = json.loads(state_path.read_text())["run"]["done"]["recovery"]
    assert set(staged) < {"1006", "1005", "1004", "1003", "1002"}
    assert "1004" not in staged  # the failed one is retried, not remembered as "none"
    first_pass = {r.path for r in api.requests if "/recovery" in r.path}

    del api.outages["/v2/cycle/1004/recovery"]
    api.requests.clear()
    result = run(api, state_path)
    second_pass = {r.path for r in api.requests if "/recovery" in r.path}

    assert not second_pass & {f"/v2/cycle/{c}/recovery" for c in staged}
    assert "/v2/cycle/1004/recovery" in second_pass
    assert first_pass  # sanity: the first pass did make recovery calls
    clean = run(FakeWhoopApi(data_dir=api.data_dir), state_path.with_name("clean.json"))
    assert result.export["recovery"] == clean.export["recovery"]


def test_cycles_without_recovery_are_remembered_as_none_not_refetched(api, state_path):
    api.outages[SLEEP_ENDPOINT] = 503
    with pytest.raises(requests.HTTPError):
        run(api, state_path)
    staged = json.loads(state_path.read_text())["run"]["done"]["recovery"]
    assert None in staged.values()  # the open cycle answers 404 and that is recorded

    del api.outages[SLEEP_ENDPOINT]
    api.requests.clear()
    run(api, state_path)
    assert not [r for r in api.requests if "/recovery" in r.path]


def test_stale_checkpoint_is_discarded_and_the_window_recomputed(api, state_path):
    api.outages[SLEEP_ENDPOINT] = 503
    with pytest.raises(requests.HTTPError):
        run(api, state_path)
    del api.outages[SLEEP_ENDPOINT]

    later = NOW + timedelta(hours=7)
    result = run(api, state_path, at=later, resume_max_age=timedelta(hours=6))
    assert not result.resumed
    assert result.reused_steps == ()
    assert result.windows["cycles"][1] == later


def test_checkpoint_from_the_future_is_not_trusted(api, state_path):
    api.outages[SLEEP_ENDPOINT] = 503
    with pytest.raises(requests.HTTPError):
        run(api, state_path, at=NOW + timedelta(days=2))  # clock was wrong
    del api.outages[SLEEP_ENDPOINT]
    assert not run(api, state_path).resumed


def test_repeated_failures_never_lose_what_was_fetched(api, state_path):
    api.outages[SLEEP_ENDPOINT] = 503
    for _ in range(3):
        with pytest.raises(requests.HTTPError):
            run(api, state_path)
    del api.outages[SLEEP_ENDPOINT]
    api.outages["/v2/activity/workout"] = 500
    with pytest.raises(requests.HTTPError):
        run(api, state_path)
    done = json.loads(state_path.read_text())["run"]["done"]
    assert {"cycles", "recovery", "sleep"} <= set(done)  # sleep now finished too
    del api.outages["/v2/activity/workout"]
    result = run(api, state_path)
    assert result.resumed
    assert "sleep" in result.reused_steps


def test_transient_errors_are_retried_without_touching_the_state(api, state_path):
    from .fakes import FakeResponse

    api.scripted[SLEEP_ENDPOINT] = [FakeResponse(status_code=503)]
    client = WhoopClient(
        api.access_token,
        session=api,
        retry=RetryPolicy(max_attempts=3, sleep=lambda _s: None, rng=lambda: 0.0),
    )
    sync_export(client, state_path, initial_days=INITIAL_DAYS, now=lambda: NOW)
    assert json.loads(state_path.read_text())["run"] is None


# ----------------------------------------------------------- state files


def test_missing_state_file_is_a_fresh_state(tmp_path):
    state = SyncState.load(tmp_path / "nope.json")
    assert state.high_water == {}
    assert state.run is None


@pytest.mark.parametrize(
    "content",
    ["{not json", "[]", '{"version": 99}', '{"version": 1, "high_water": {"cycles": "nope"}}'],
)
def test_corrupt_state_is_an_error_not_a_silent_reset(tmp_path, content):
    path = tmp_path / "s.json"
    path.write_text(content)
    with pytest.raises(StateError, match="not a valid sync state file"):
        SyncState.load(path)


def test_corrupt_state_stops_a_sync_before_any_request(api, state_path):
    state_path.parent.mkdir(parents=True)
    state_path.write_text("{oops")
    with pytest.raises(StateError):
        run(api, state_path)
    assert api.requests == []


def test_unreadable_checkpoint_is_ignored_with_a_fresh_window(api, state_path):
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        json.dumps({"version": 1, "high_water": {}, "run": {"end": NOW.isoformat()}})
    )
    result = run(api, state_path)
    assert not result.resumed
    assert len(result.export["cycles"]) == 5


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [({"overlap": timedelta(days=-1)}, "overlap"), ({"initial_days": 0}, "initial_days")],
)
def test_argument_validation(api, state_path, kwargs, message):
    with pytest.raises(ValueError, match=message):
        run(api, state_path, **kwargs)
