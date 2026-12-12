"""Incremental, resumable WHOOP sync driven by a persisted high-water mark.

``WhoopClient.fetch_export(days)`` always refetches a fixed trailing window. That
is simple, but it re-downloads data it already has, and one failure late in the
run throws away everything fetched before it. :func:`sync_export` fixes both:

**High-water mark.** After a run completes, the state file records, per
collection (``cycles``, ``sleep``, ``workouts``), the end of the window that was
fetched. The next run starts there *minus an overlap window*: WHOOP re-scores
records after the fact (a nap merged into a night, a cycle that was still open),
so a record we saw yesterday can differ today. The overlap re-reads those; the
DuckDB loader's hash-based upserts make the repeat harmless. The mark is the
*window end*, not the newest record's timestamp, so a quiet stretch cannot make
it drift backwards or stall.

**Resumable.** A run fixes its window up front and checkpoints each finished
step (profile, body, cycles, per-cycle recovery, sleep, workouts) into the state
file. If the process dies on step four, the next run reuses the same window and
the finished steps, and fetches only what is left. A checkpoint older than
``resume_max_age`` is discarded instead, so a run abandoned for a week does not
resurrect a stale window. The high-water mark only moves when the *whole* run
succeeds, which is what makes "no gaps" provable: it never points past data we
failed to fetch.

The state file holds health data while a run is in flight (the staged records),
so it is written ``0600``, atomically, and git-ignored. Staged records are
removed as soon as the run commits.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .client import (
    BODY_ENDPOINT,
    CYCLE_ENDPOINT,
    PROFILE_ENDPOINT,
    SLEEP_ENDPOINT,
    WORKOUT_ENDPOINT,
    WhoopClient,
)
from .summary import build_daily_summary

logger = logging.getLogger(__name__)

STATE_VERSION = 1
DEFAULT_STATE_FILE = Path(".whoop_sync_state.json")
DEFAULT_OVERLAP = timedelta(days=3)
DEFAULT_RESUME_MAX_AGE = timedelta(hours=6)
DEFAULT_INITIAL_DAYS = 7

# Collection name -> endpoint. Recovery has no window of its own: it is fetched
# per cycle, so it follows ``cycles``.
COLLECTIONS: dict[str, str] = {
    "cycles": CYCLE_ENDPOINT,
    "sleep": SLEEP_ENDPOINT,
    "workouts": WORKOUT_ENDPOINT,
}


class StateError(ValueError):
    """The sync state file exists but cannot be understood."""


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass
class SyncState:
    """What survives between runs (and between a crashed run and its retry)."""

    high_water: dict[str, datetime] = field(default_factory=dict)
    # In-flight run, or ``None`` when the last run committed.
    run: dict[str, Any] | None = None

    @classmethod
    def load(cls, path: Path) -> SyncState:
        """Read ``path``; a missing file is a fresh state, a corrupt one is an error.

        Corruption is surfaced rather than papered over: silently starting from
        scratch would quietly fall back to the initial window and leave a gap.
        """
        if not path.is_file():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("version") != STATE_VERSION:
                raise StateError(f"unsupported state version {raw.get('version')!r}")
            return cls(
                high_water={k: _parse(v) for k, v in raw.get("high_water", {}).items()},
                run=raw.get("run"),
            )
        except (json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
            raise StateError(
                f"{path} is not a valid sync state file ({exc}); fix or delete it "
                "(deleting it means the next run refetches the initial window)"
            ) from exc

    def save(self, path: Path) -> None:
        """Write atomically (temp file + rename) with ``0600`` permissions."""
        doc = {
            "version": STATE_VERSION,
            "high_water": {k: _iso(v) for k, v in sorted(self.high_water.items())},
            "run": self.run,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


@dataclass(frozen=True)
class SyncResult:
    export: dict[str, Any]
    resumed: bool
    # Steps skipped because an earlier, interrupted run had already finished them.
    reused_steps: tuple[str, ...]
    windows: dict[str, tuple[datetime, datetime]]


def plan_windows(
    state: SyncState,
    end: datetime,
    *,
    overlap: timedelta,
    initial_days: int,
) -> dict[str, datetime]:
    """Start of the fetch window per collection.

    That is the collection's high-water mark minus ``overlap``, or ``initial_days``
    back from ``end`` when there is no mark yet. There is deliberately no upper
    bound on the gap: a store that has not been fed for months backfills it in one
    run instead of silently leaving a hole.
    """
    starts: dict[str, datetime] = {}
    for name in COLLECTIONS:
        mark = state.high_water.get(name)
        start = end - timedelta(days=initial_days) if mark is None else mark - overlap
        starts[name] = min(start, end)
    return starts


def _usable_checkpoint(
    state: SyncState, now: datetime, max_age: timedelta
) -> dict[str, Any] | None:
    run = state.run
    if not run:
        return None
    try:
        started = _parse(run["end"])
        stale = now - started > max_age
        # A checkpoint from the future means the clock moved; do not trust it.
        if stale or started > now + timedelta(minutes=5):
            logger.info("Discarding stale sync checkpoint from %s", run["end"])
            return None
        _ = {k: _parse(v) for k, v in run["starts"].items()}
        if set(run["starts"]) != set(COLLECTIONS) or not isinstance(run["done"], dict):
            return None
    except (KeyError, TypeError, ValueError):
        logger.warning("Ignoring unreadable sync checkpoint")
        return None
    return run


def sync_export(
    client: WhoopClient,
    state_path: Path = DEFAULT_STATE_FILE,
    *,
    overlap: timedelta = DEFAULT_OVERLAP,
    initial_days: int = DEFAULT_INITIAL_DAYS,
    resume_max_age: timedelta = DEFAULT_RESUME_MAX_AGE,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> SyncResult:
    """Fetch everything since the last successful run and commit the new high-water mark.

    Raises whatever the client raises; in that case the state file keeps the
    steps that did finish, so calling again resumes instead of starting over.
    """
    if overlap < timedelta(0):
        raise ValueError("overlap must be >= 0")
    if initial_days < 1:
        raise ValueError("initial_days must be >= 1")

    state = SyncState.load(state_path)
    current = now()
    checkpoint = _usable_checkpoint(state, current, resume_max_age)
    resumed = checkpoint is not None
    if checkpoint is None:
        end = current
        starts = plan_windows(state, end, overlap=overlap, initial_days=initial_days)
        checkpoint = {"end": _iso(end), "starts": {k: _iso(v) for k, v in starts.items()}}
        checkpoint["done"] = {}
        logger.info(
            "Sync window per collection: %s -> %s",
            {k: v.date().isoformat() for k, v in starts.items()},
            end.isoformat(),
        )
    else:
        end = _parse(checkpoint["end"])
        starts = {k: _parse(v) for k, v in checkpoint["starts"].items()}
        logger.info(
            "Resuming interrupted sync (window ending %s); finished steps: %s",
            end.isoformat(),
            sorted(checkpoint["done"]) or "none",
        )
    state.run = checkpoint
    done: dict[str, Any] = checkpoint["done"]
    reused: list[str] = []

    def step(name: str, produce: Callable[[], Any]) -> Any:
        if name in done:
            reused.append(name)
            return done[name]
        value = produce()
        done[name] = value
        state.save(state_path)  # checkpoint: a crash after this line never repeats the step
        return value

    # Persist the (possibly new) window before the first request so even a crash
    # during step one resumes with the same window.
    state.save(state_path)

    profile = step("profile", lambda: client.get_optional(PROFILE_ENDPOINT))
    body = step("body", lambda: client.get_optional(BODY_ENDPOINT))
    cycles = step("cycles", lambda: client.paginate(CYCLE_ENDPOINT, starts["cycles"], end))
    recovery = _recovery_step(client, cycles, done, state, state_path, reused)
    sleep = step("sleep", lambda: client.paginate(SLEEP_ENDPOINT, starts["sleep"], end))
    workouts = step("workouts", lambda: client.paginate(WORKOUT_ENDPOINT, starts["workouts"], end))

    # Everything succeeded: advance the marks and drop the staged records together.
    for name in COLLECTIONS:
        state.high_water[name] = end
    state.run = None
    state.save(state_path)

    earliest = min(starts.values())
    export = {
        "export_date": end.isoformat(),
        "period": {
            "start": earliest.isoformat(),
            "end": end.isoformat(),
            "days": max(1, (end - earliest).days),
        },
        "profile": profile,
        "body_measurements": body,
        "cycles": cycles,
        "recovery": recovery,
        "sleep": sleep,
        "workouts": workouts,
        "summary": build_daily_summary(cycles, recovery, sleep, workouts),
    }
    logger.info(
        "Synced %d cycles, %d recovery, %d sleep, %d workouts (%d step(s) reused)",
        len(cycles),
        len(recovery),
        len(sleep),
        len(workouts),
        len(reused),
    )
    return SyncResult(
        export=export,
        resumed=resumed,
        reused_steps=tuple(reused),
        windows={name: (starts[name], end) for name in COLLECTIONS},
    )


CHECKPOINT_EVERY = 25


def _recovery_step(
    client: WhoopClient,
    cycles: list[dict[str, Any]],
    done: dict[str, Any],
    state: SyncState,
    state_path: Path,
    reused: list[str],
) -> list[dict[str, Any]]:
    """Fetch recovery per cycle, checkpointing progress so a failure keeps what it got.

    ``done["recovery"]`` maps cycle id -> recovery document, or ``None`` for a
    cycle WHOOP has no recovery for (404), so those are not asked about again.
    """
    by_cycle: dict[str, dict[str, Any] | None] = done.setdefault("recovery", {})
    pending = [c for c in cycles if c.get("id") is not None and str(c["id"]) not in by_cycle]
    if not pending:
        if cycles:
            reused.append("recovery")
    else:
        try:
            for count, cycle in enumerate(pending, start=1):
                by_cycle[str(cycle["id"])] = client.fetch_recovery(cycle)
                if count % CHECKPOINT_EVERY == 0:
                    state.save(state_path)
        finally:
            state.save(state_path)
    return [rec for c in cycles if (rec := by_cycle.get(str(c.get("id")))) is not None]
