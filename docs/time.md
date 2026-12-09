# Time zones, DST and travel

Wearable data is about nights and days, and both are defined by the wearer's local clock, which
moves: twice a year with DST, and whenever they fly. This page states the rules the pipeline
follows and the guarantees the tests check. All examples are synthetic.

## The model

* **Every instant keeps its own UTC offset.** `SleepSession.start/end` and `Workout.start/end` are
  timezone-aware datetimes carrying the offset the wearer's clock had *at that instant*. A night
  can start at `-04:00` and end at `+01:00` (a red-eye), or start at `+00:00` and end at `+01:00`
  (UK spring-forward). There is no separate time-zone column to fall out of sync.
* **Offsets are frozen, not zones.** The schema converts any `tzinfo` (a `zoneinfo.ZoneInfo`, a
  `pytz` zone, anything) to a fixed `datetime.timezone` holding the offset in effect at that
  instant (`health_pipeline.schema.as_fixed_offset`). See [Why freeze offsets](#why-freeze-offsets).
* **Durations are elapsed time.** `end - start` and `Workout.duration_s` are real seconds. A night
  from 23:00 EDT to 06:00 EST is 8 hours, not the 7 the clock suggests.
* **Storage keeps the offset.** JSON stores ISO-8601 with the offset. DuckDB's `TIMESTAMPTZ`
  normalises to UTC and drops it, so the store keeps a UTC `TIMESTAMP` plus an `*_offset_s`
  column per instant and materialises the local `day`.

## Which day does it belong to?

| Record | Day | On whose clock |
| --- | --- | --- |
| Sleep, and the recovery computed from it | the date you **woke up** | the offset at `end` |
| Workout | the date it **started** | the offset at `start` |
| WHOOP cycle (day strain) | the date of the cycle's midpoint | the cycle's `timezone_offset` |
| Apple Health daily totals | each sample's start date | that sample's offset |

The offset at the *start* of a sleep never matters, so falling asleep in one zone and waking in
another dates the night where you woke, and a DST change during the night cannot move it to
another day.

### Consequences worth knowing

* **Crossing the date line eastbound repeats a day.** Auckland (+12) to Honolulu (−10): two nights
  can both wake on local 10 July. Both sleeps are kept (in the dataset and in DuckDB, keyed by
  source id); the daily view shows the longer one as that day's night. A per-day record such as
  `DailyRecovery` has one row per `(source, day)`, so only one of the two recoveries survives in
  the store (the last one loaded).
* **Westbound skips a day.** Honolulu to Auckland: a night ending on 10 July is followed 26 hours
  later by one ending on 12 July, and 11 July has none. Unless another record (a workout, a WHOOP cycle) lands on 11 July, the
  data-quality coverage check reports a one-day gap, which it is on the wearer's calendar.
* **Wake days are monotonic only at a fixed offset.** Whenever the offset drops by more than the
  time since local midnight (eastbound across the date line most of all: wake in Auckland on
  10 July, then nap in Honolulu on the evening of 9 July), a later wake-up gets an earlier date.
  Nothing in the pipeline assumes otherwise: records are ordered by instant and grouped by day,
  and the property tests assert monotonicity only at one fixed offset.
* **Sources report offsets differently.** WHOOP sends UTC plus one `timezone_offset` per record,
  so both ends of a WHOOP sleep share it (the sample generator uses the offset at waking).
  Apple Health writes each sample with its own offset; Oura sends local ISO timestamps.
* **The legacy WHOOP `summary`** (in the Drive export) still keys by UTC start date, for
  compatibility with files already written. The unified model is the one to analyse.

## Why freeze offsets

Python compares and subtracts two aware datetimes that share the *same* `tzinfo` object by wall
clock, ignoring their offsets. With a `ZoneInfo`, both ends of a night usually do share it:

```python
>>> ny = ZoneInfo("America/New_York")
>>> datetime(2026, 11, 1, 6, tzinfo=ny) - datetime(2026, 10, 31, 23, tzinfo=ny)
datetime.timedelta(seconds=25200)          # 7 h; the real answer is 8 h
>>> datetime(2026, 11, 1, 1, 20, tzinfo=ny, fold=1) < datetime(2026, 11, 1, 1, 30, tzinfo=ny)
True                                        # yet 01:20 EST is 50 min *after* 01:30 EDT
```

So a sleep handed zone-aware times would get the wrong duration, or be rejected as ending before
it started. On top of that, PEP 495 makes `==` between a repeated-hour (`fold=1`) time and any
other zone always `False`. Fixed offsets have none of these problems, keep the wall-clock fields
for display, and round-trip through JSON and DuckDB unchanged. The cost is that a record no longer
knows its zone *name*, so "what will the offset be tomorrow?" is not answerable from the data; the
pipeline never needs to ask.

## Sample data in a real zone

`python -m whoop_exporter.sample --timezone Europe/London` simulates an athlete living by the
London clock: wake-ups stay near 06:15 local across DST changes, each record's
`timezone_offset` follows the zone, durations are elapsed time (the generator does all arithmetic
on UTC instants and only converts to local time to read the clock), and the export period runs
from local midnight to local midnight, so it is an hour shorter across spring-forward. The
committed sample keeps its fixed `+05:30` offset and is byte-for-byte unchanged.

## How it is tested

* `tests/test_time_properties.py` (Hypothesis): instants from 1971 to 2099 in every IANA zone and
  in fixed offsets from −12:00 to +14:00, with either `fold`; spans built to straddle a real DST
  change of one of the ~200 zones that observe it. Properties: freezing keeps instant, offset and
  wall clock; durations equal UTC arithmetic; the wake day is the local date at `end` and ignores
  the start's offset; JSON and DuckDB round trips keep instants, offsets and day (and the stored
  `day` column agrees with Python's); WHOOP and Apple Health parsing keep offsets; the daily view
  is keyed by wake day.
* `tests/test_timezones.py`: the named cases above, including the generator across the UK
  spring-forward (one night per local day, no gaps or duplicates).
