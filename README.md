# health-data-pipeline

[![CI](https://github.com/sidchi/health-data-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/sidchi/health-data-pipeline/actions/workflows/ci.yml)
[![Demo site](https://github.com/sidchi/health-data-pipeline/actions/workflows/pages.yml/badge.svg)](https://sidchi.github.io/health-data-pipeline/)
[![Release](https://img.shields.io/github/v/release/sidchi/health-data-pipeline)](CHANGELOG.md)

**[Live demo](https://sidchi.github.io/health-data-pipeline/)** (synthetic sample data) ·
[Architecture](docs/architecture.md) · [Decision records](docs/adr/README.md) · [Changelog](CHANGELOG.md) · [Roadmap](ROADMAP.md)

Exports [WHOOP](https://developer.whoop.com/) recovery, sleep, strain and workout data
and writes one JSON document per day (raw records + a per-day summary) to Google Drive.
It runs two ways from the same code:

| Entry point | Where it runs | Auth | Output |
|---|---|---|---|
| `whoop.py` | your laptop | browser OAuth on first run, tokens cached locally | local JSON file + optional Drive upload |
| `main.py` (`trigger_upload`) | Google Cloud Function, triggered by Cloud Scheduler | refresh token in Secret Manager, service account for Drive | Drive (Shared Drive) |

Around that exporter sits a multi-source pipeline: WHOOP, Apple Health and Oura exports are
normalised into one schema, kept in DuckDB with idempotent incremental loads, summarised into
weekly reports with anomaly and illness flags, and charted by a React dashboard.

| Dashboard | Weekly insights report |
| --- | --- |
| [![Dashboard, light mode](docs/screenshots/dashboard-light.png)](https://sidchi.github.io/health-data-pipeline/) | [![The synthetic sample's illness week](docs/screenshots/insights-report.png)](https://sidchi.github.io/health-data-pipeline/insights/insights-2026-W04-whoop.html) |
| [Dark mode](docs/screenshots/dashboard-dark.png) · [phone](docs/screenshots/dashboard-mobile.png) | Three days flagged as a possible illness signal |

```mermaid
flowchart LR
    W["WHOOP API"] --> X["whoop_exporter<br/>CLI or Cloud Function"]
    X --> E[("daily export JSON<br/>(Drive / local)")]
    A["Apple Health / Oura exports"] --> C
    E --> C["health_pipeline<br/>connectors → unified schema"]
    C --> D[("DuckDB")]
    D --> V["daily view"] --> UI["React dashboard"]
    D --> I["weekly insights"] --> UI
```

[docs/architecture.md](docs/architecture.md) has the full picture: the token-rotation sequence in
the Cloud Function, how a pipeline run stays idempotent, where each piece runs, and the design
trade-offs.

> **Privacy:** this repository contains code and synthetic test fixtures only. Exports,
> tokens and credentials are git-ignored and must never be committed.

## Quick start: one command, sample data

With Docker (Compose v2), no accounts and no credentials:

```bash
docker compose up --build
# open http://localhost:8080  (dashboard)  and  http://localhost:8080/insights/  (weekly reports)
docker compose down -v      # stop and delete the data volume
```

```
 compose.yaml
 ┌──────────────────────────────┐   pipeline-data volume        ┌────────────────────────────┐
 │ pipeline  (runs once, exits) │   /data                       │ dashboard  (nginx :8080)   │
 │ python -m health_pipeline.run│──▶ health.duckdb               │ static React build         │
 │ sample → DuckDB → daily view │   public/data/daily.json ─────▶│ /data/daily.json  (ro)     │
 │        → weekly insights     │   public/insights/*.json|md ──▶│ /insights/        (ro)     │
 └──────────────────────────────┘                                └────────────────────────────┘
   network: none, read-only rootfs,       starts only after the        127.0.0.1 only
   non-root, all caps dropped             pipeline exited 0
```

The `pipeline` service loads the committed synthetic WHOOP sample into DuckDB, then publishes the
dashboard's daily view and the weekly insight reports, all read back **from the store**, and
exits. `dashboard` waits for it to succeed and serves the app plus that output. Running `up` again
re-runs the pipeline. The sample is already loaded, so it is skipped and the outputs come out
byte-identical. Set `DASHBOARD_PORT` to use a port other than 8080.

The same job runs without Docker:

```bash
pip install -r requirements-pipeline.txt
python -m health_pipeline.run --data-dir .local-run/       # git-ignored
# .local-run/public/ now holds data/daily.json, data/quality.json, data/reconciled.json and insights/
```

**Your own exports.** [`compose.own-data.yaml`](compose.own-data.yaml) mounts `./exports`
(git- and docker-ignored) read-only and writes to a separate `own-data` volume, so personal
data never shares a volume with the sample:

```bash
mkdir -p exports && cp ~/Downloads/WhoopExport-2026-01-15.json exports/
WHOOP_EXPORT=WhoopExport-2026-01-15.json \
  docker compose -f compose.yaml -f compose.own-data.yaml up --build
```

The container runs as an unprivileged user, so the export must be readable by others (`chmod
o+r`). Later exports add to the store instead of replacing it. Edit the overlay's `command` to
load Oura (`--oura`) or Apple Health (`--apple-health`) files.

Design choices worth knowing:

* **The store is the source of truth.** The dashboard and reports are rebuilt from everything in
  DuckDB, not from this run's files. That is what makes runs incremental. It also caught a real
  bug: the daily view listed a day's workouts in insertion order, so the same records read back
  from the store (ordered by key) gave a different file. `HealthDataset.daily()` now sorts first.
* **Atomic publishing.** Every output file is written to a temp file and `os.replace`d, so nginx
  never serves a half-written `daily.json` while a re-run is in progress.
* **Only `public/` is served.** The volume is mounted read-only into nginx, and only its
  `public/` directory is a document root. The DuckDB file is never reachable over HTTP, and a
  test pins that.
* **Small, locked-down images.** The pipeline image holds only `health_pipeline` and the sample
  (no WHOOP exporter, no Google libraries; [`requirements-pipeline.txt`](requirements-pipeline.txt),
  which a test checks against the package's imports). The dashboard image is a multi-stage build
  onto `nginx-unprivileged`. Both run with a read-only root filesystem and no capabilities. The
  pipeline has no network at all.
* **Verified end to end in CI.** The `compose` job builds both images, starts the stack and runs
  [`tools/compose_smoke.py`](tools/compose_smoke.py). It checks the served daily view equals the
  committed one, the illness-week report equals `sample_data/insights/`, the store returns 404,
  and a second pipeline run is a no-op.

## Demo site

The [live demo](https://sidchi.github.io/health-data-pipeline/) is the Compose stack's output as
a static site, rebuilt from the committed synthetic sample on every push to `main`
([`pages.yml`](.github/workflows/pages.yml)). One script builds it locally too:

```bash
pip install -r requirements-pipeline.txt     # plus Node 22 for the dashboard
tools/build_demo_site.sh                      # -> site/ (git-ignored)
python -m http.server -d site 8000            # http://localhost:8000
```

[`tools/build_site.py`](tools/build_site.py) assembles the dashboard build and a pipeline run.
It copies only an allowlist from the pipeline (`data/daily.json`, `insights-*.json|md`), so the
DuckDB store cannot be published even by accident, and it renders the reports to HTML with an
index, since a static host has no nginx autoindex. Pull requests build and check the site; only
`main` deploys.

Screenshots in `docs/screenshots/` are captured from that build with headless Chromium:

```bash
pip install playwright && playwright install chromium
python -m tools.screenshots
```

## Exporter architecture

```
            ┌────────────── whoop_exporter ───────────────┐
whoop.py ──▶│ cli      ─┐                                  │
            │           ├─▶ auth ──▶ WHOOP OAuth token API │
main.py ───▶│ gcp      ─┘   client ──▶ WHOOP REST API v1/v2 │
            │ (Secret Mgr)   │                              │
            │                ▼                              │
            │             summary (per-day aggregation)     │
            │                │                              │
            │                ▼                              │
            │             drive (idempotent upsert) ──▶ Google Drive
            │ config (env > .config.json > defaults)        │
            └───────────────────────────────────────────────┘
```

* **`config`** – every deployment-specific value (client credentials, Drive folder, secret name,
  look-back window) comes from environment variables or a git-ignored `.config.json`.
* **`auth`** – token exchange/refresh. WHOOP *rotates* refresh tokens, so callers persist the new
  one immediately (Secret Manager version in the cloud, `0600` file locally).
* **`client`** – paginated fetches with timeouts and a page cap; recovery is fetched per cycle and
  missing recoveries (404 for in-progress cycles) are skipped. Any other recovery failure
  propagates, so a 503 never masquerades as "no recovery".
* **`retry`** – every GET goes through a retry policy (see [Resilient sync](#resilient-sync)).
* **`sync`** – incremental, resumable fetching from a persisted high-water mark.
* **`drive`** – `WhoopExport-YYYY-MM-DD.json` is created or replaced in place, so retries are safe.

## Configuration

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `WHOOP_CLIENT_ID` | yes | — | WHOOP developer app client id |
| `WHOOP_CLIENT_SECRET` | yes | — | WHOOP developer app client secret |
| `GDRIVE_FOLDER_ID` | Cloud Function: yes; CLI: optional | — | Drive folder (or Shared Drive folder) to write into |
| `WHOOP_SECRET_ID` | no | `whoop-refresh-token` | Secret Manager secret holding the refresh token |
| `DAYS_BACK` | no | `7` | Days of history per export (1–365) |
| `WEBHOOK_STATE_BUCKET` | webhook function: yes | — | Cloud Storage bucket for the webhook delivery ledger |
| `WEBHOOK_TOLERANCE_SECONDS` | no | `300` | Webhook: max age/skew of the signed timestamp (30–3600) |
| `EXPORT_PATH` | no | current directory | CLI output directory |
| `WHOOP_EXPORTER_CONFIG` | no | `./.config.json` | Alternative path for the JSON config file |

Environment variables win over values in the JSON file. Copy
[`.config.example.json`](.config.example.json) to `.config.json` for local use.

## Local setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-local.txt
cp .config.example.json .config.json   # then fill in your values
```

### WHOOP OAuth

1. Create an app at the [WHOOP Developer Dashboard](https://developer-dashboard.whoop.com/).
2. Add the redirect URI `http://localhost:8080/callback`.
3. Request scopes: `read:recovery read:sleep read:workout read:cycles read:body_measurement read:profile offline`
   (`offline` is what grants a refresh token).
4. Put the client id and secret in `.config.json`.

### Google Drive (optional, local)

1. In Google Cloud Console, enable the Drive API and create an **OAuth client ID** of type *Desktop app*.
2. Download it as `credentials.json` into the repo root (git-ignored).
3. Set `GDRIVE_FOLDER_ID` to the id at the end of the folder's URL.

### Run

```bash
python whoop.py                 # DAYS_BACK days, writes JSON, uploads if configured
python whoop.py --days 21 --out ./exports --no-drive
python whoop.py --duckdb health.duckdb               # also load the export into DuckDB
python whoop.py --duckdb health.duckdb --incremental # fetch only since the last stored day
python whoop.py --state                               # resumable, from a persisted high-water mark
```

The first run opens a browser for WHOOP consent (and Google consent if Drive is configured).
Tokens are cached in `.whoop_token.json` / `.gdrive_token.json` with `0600` permissions.

## Resilient sync

Two independent pieces keep a flaky network or WHOOP's rate limits from costing you data.

**Retries (always on).** Every API call retries `429`, `500`, `502`, `503`, `504`, connection
errors and timeouts, up to 5 attempts. A `429`'s `Retry-After` header (seconds or an HTTP date)
decides the wait, capped at 60 s so a bad header cannot park a Cloud Function for an hour;
otherwise the wait is *full-jitter* exponential backoff (a random time in
`[0, min(60, 2^n)]` seconds), which keeps clients from retrying in lock-step. `400`, `401`,
`403` and `404` are never retried. A page that fails is retried on its own, so pagination
continues from the same `nextToken` rather than restarting.

**Incremental, resumable runs (`--state`).**

```bash
python whoop.py --state                        # state in .whoop_sync_state.json
python whoop.py --state ~/whoop/sync.json --overlap-days 5 --duckdb health.duckdb
```

* The state file stores a **high-water mark** per collection (cycles, sleep, workouts): the end
  of the last window that was fetched *completely*. The next run starts at the mark minus an
  **overlap** (3 days by default) because WHOOP re-scores records after the fact: a cycle that
  was still open, a nap merged into a night. Repeats are harmless; the DuckDB loader only
  rewrites rows whose content hash changed.
* A run fixes its window up front and **checkpoints every finished step** (profile, body, cycles,
  recovery per cycle, sleep, workouts). If it dies, the next run reuses the same window and the
  finished steps and fetches only what is left. A checkpoint older than six hours is discarded
  rather than resurrected.
* The mark moves only when the whole run succeeds, so it can never point past data that was not
  fetched. A long outage backfills the entire gap in one run.
* The file holds health records while a run is in flight, so it is written atomically with
  `0600` permissions, cleared on success and git-ignored. A corrupt file is an error (exit
  code 2), not a silent reset to the default window, which would leave a gap.

`--state` is the alternative to `--incremental`, which derives its start from the DuckDB store.
Use `--state` when the store is not the source of truth (Drive-only runs) or you want resumption;
the two flags cannot be combined, and neither can `--state` and `--days`.

The Cloud Function gets the retries but not `--state`: its filesystem is ephemeral, and it already
refetches `DAYS_BACK` days idempotently. Persisting the mark in Cloud Storage is a possible follow-up.

## Cloud Function deployment

One-time setup (replace the placeholders):

```bash
PROJECT=your-gcp-project
REGION=us-central1
SA=whoop-exporter@$PROJECT.iam.gserviceaccount.com

gcloud services enable cloudfunctions.googleapis.com cloudscheduler.googleapis.com \
  secretmanager.googleapis.com drive.googleapis.com run.googleapis.com --project $PROJECT
gcloud iam service-accounts create whoop-exporter --project $PROJECT

# Seed the refresh token (run whoop.py once locally, then copy refresh_token from .whoop_token.json)
printf '%s' "$REFRESH_TOKEN" | gcloud secrets create whoop-refresh-token --data-file=- --project $PROJECT
# The function both reads and adds versions (token rotation):
gcloud secrets add-iam-policy-binding whoop-refresh-token --project $PROJECT \
  --member serviceAccount:$SA --role roles/secretmanager.secretAccessor
gcloud secrets add-iam-policy-binding whoop-refresh-token --project $PROJECT \
  --member serviceAccount:$SA --role roles/secretmanager.secretVersionAdder
```

Share the destination **Shared Drive** folder with `$SA` as *Content manager* (a service account
has no "My Drive" storage of its own). Then deploy:

```bash
gcloud functions deploy whoop-export --gen2 --runtime python312 --region $REGION \
  --source . --entry-point trigger_upload --trigger-http --no-allow-unauthenticated \
  --service-account $SA \
  --set-env-vars GDRIVE_FOLDER_ID=your-folder-id,DAYS_BACK=7 \
  --set-secrets WHOOP_CLIENT_ID=whoop-client-id:latest,WHOOP_CLIENT_SECRET=whoop-client-secret:latest

gcloud scheduler jobs create http whoop-export-daily --location $REGION \
  --schedule "0 9 * * *" --time-zone "Etc/UTC" \
  --uri "$(gcloud functions describe whoop-export --gen2 --region $REGION --format 'value(serviceConfig.uri)')" \
  --oidc-service-account-email $SA
```

(`--set-secrets` assumes you also stored the client id/secret as secrets; plain
`--set-env-vars` works too but keeps the secret in the function config.) `.gcloudignore`
keeps tests, the CLI and local credentials out of the upload.

### Terraform (recommended)

[`infra/terraform`](infra/terraform/README.md) manages all of the above as code — APIs,
least-privilege service accounts, Secret Manager secrets (containers and IAM only; values stay out
of state), the 2nd-gen function, the Scheduler job with OIDC auth — plus keyless deploys from
GitHub Actions through Workload Identity Federation. The source zip is built by
`python -m tools.package_function` from the same `.gcloudignore`, deterministically, so an
unchanged tree plans as a no-op.

```bash
python -m tools.package_function --out dist
terraform -chdir=infra/terraform init -backend-config="bucket=<state-bucket>"
terraform -chdir=infra/terraform apply
```

See its README for the one-time bootstrap and the GitHub Actions setup.

The handler returns HTTP 500 on any failure so Cloud Scheduler's retry policy kicks in; the
response body never contains exception details (they go to Cloud Logging).

## WHOOP webhooks

Polling once a day means a re-scored night shows up a day late. WHOOP can instead push a small
notification (`sleep.updated`, `recovery.updated`, `workout.updated` and the matching `.deleted`
events) when a record changes. The `whoop_webhook` Cloud Function (`main.py`, logic in
`whoop_exporter/webhook.py`) turns each notification into one targeted API call:

1. **Verify.** The signature is `base64(HMAC-SHA256(client_secret, timestamp + raw body))`
   (`X-WHOOP-Signature`, `X-WHOOP-Signature-Timestamp`). It is compared in constant time over the
   *raw* bytes, and a correctly signed request whose timestamp is more than 5 minutes off is
   rejected as a replay. Nothing else (no Drive, Storage or WHOOP client, no token refresh) is
   created until this passes, because the URL is public. Bad signature: 401. Malformed body: 400.
   Unsupported event types are acknowledged (200) and ignored, so WHOOP does not retry them.
2. **De-duplicate.** WHOOP delivers at least once and retries anything that is not a 2xx. A
   *delivery ledger* in Cloud Storage records each delivery (keyed by event type, id and
   `trace_id`) as `processing` with a 2-minute lease, then `done`. Creation uses a generation
   precondition (`if_generation_match=0`), so exactly one of any number of concurrent copies
   wins; the others get 200 (done) or 503 (still in progress, so WHOOP asks again later). A
   crashed claimant's lease expires and the next retry takes over, again by generation
   precondition. A genuine re-score carries a new `trace_id`, so it is *not* mistaken for a
   duplicate.
3. **Fetch only what changed.** `sleep.updated` and `workout.updated` fetch that one record by id;
   `recovery.updated` carries the id of the *sleep* the recovery was scored from, so the handler
   resolves sleep, then cycle, then the per-cycle recovery (the same shape the batch export has).
   The result is written to the Drive folder as `WhoopRecord-<kind>-<id>.json`, replaced in
   place. `*.deleted` writes a tombstone (`"deleted": true`) without calling the API.
4. **Acknowledge or retry.** On any failure the claim is released and the handler answers 500, so
   WHOOP redelivers; on success the delivery is marked done.

Because the handler always writes the record's *current* state, late and out-of-order deliveries
converge: an `updated` that arrives after the record was deleted finds a 404, writes nothing and
cannot resurrect it.

Deploy it with Terraform (`enable_webhook = true`, see [infra/terraform](infra/terraform/README.md)),
register the `webhook_url` output in the WHOOP developer dashboard (webhook model version v2), and
share the Drive folder with the `webhook_service_account`. To exercise a deployment or a local
`functions-framework --target whoop_webhook` process with correctly signed requests:

```bash
export WHOOP_CLIENT_SECRET=...        # from the environment, never the command line
python -m tools.replay_webhook --url http://localhost:8080 \
    --type sleep.updated --id <one of your sleep ids> --repeat 3   # 1x stored, 2x duplicate
python -m tools.replay_webhook --url ... --id <id> --age 3600       # signed an hour ago: 401
```

The unit tests replay a recorded delivery log (`tests/fixtures/webhooks/replay.json`: duplicates,
a re-score, a delete followed by a late update, a stale replay) against the handler.

**Trade-offs.** The webhook and the daily export share one rotating refresh token. Both functions
run one request at a time, and a refresh that is rejected re-reads the secret once and retries if
a sibling rotated it in between, but two *different* functions can still collide; the daily
export remains the safety net that backfills anything a delivery missed. The `WhoopRecord-*.json`
files are not yet read by `health_pipeline`; merging them into the DuckDB store is a follow-up.
Recovery ids in the v2 webhook are assumed to be the sleep id, per WHOOP's public documentation;
verify against a live delivery before relying on it.

## Observability

Both Cloud Functions log **one JSON object per line** on Cloud Run / Cloud Functions, so Cloud
Logging stores them as structured entries (`severity`, `message`, a Cloud Trace id per request,
and every other key as `jsonPayload`). Locally the same code prints plain text. `LOG_FORMAT=json`
or `LOG_FORMAT=text` overrides the choice; `python -m health_pipeline.run --log-format json` does
the same for the pipeline job.

Every run ends with a single summary event, `run_finished`, and everything else is built on it:

```json
{"severity":"INFO","message":"run finished in 4.6s: 28 records, newest 5.5h old","event":"run_finished","job":"whoop_export","outcome":"success","duration_seconds":4.568,"records":{"cycles":8,"recovery":8,"sleep":9,"workouts":3},"records_total":28,"data_age_hours":5.5}
{"severity":"ERROR","message":"run failed (unexpected: ConnectionError) after 2.0s","event":"run_finished","job":"whoop_export","outcome":"failure","duration_seconds":2.0,"failure_reason":"unexpected","error_type":"ConnectionError"}
```

| Field | Meaning |
|---|---|
| `job` | `whoop_export` (the Cloud Function) or `health_pipeline` (`python -m health_pipeline.run`) |
| `outcome`, `failure_reason`, `error_type` | `success`/`failure`; `config` (bad settings) or `unexpected`; the exception **class** only, never its message |
| `records_total` | records fetched (export) or in the store after the run (pipeline) |
| `records_loaded`, `quality_errors`, `quality_warnings` | pipeline only: records inserted or updated this run (0 = nothing new), and the data-quality counts |
| `data_age_hours` | age of the newest record: export = now minus the newest record time; pipeline = hours since the end of the newest day in the store. A fetch that returns nothing reports `days_back * 24`, so an empty run looks stale instead of healthy |

[`infra/terraform/observability.tf`](infra/terraform/observability.tf) turns the event into
**log-based metrics** (`*-run-failures`, `*-data-age-hours`, `*-records`, `*-run-duration`, plus
the pipeline's `*-pipeline-quality-errors` and `*-pipeline-records-loaded` when
`pipeline_job_logs = true`) and two **alert policies**:

| Alert | Fires when | Why this threshold |
|---|---|---|
| failed runs | `failed_runs_alert_threshold` (default 2) runs fail within an hour | Cloud Scheduler retries a failed run, so one failure that its retry fixes should not page; a run that fails every attempt (1 + `retry_count`) does |
| stale data | the newest record a run fetched is older than `max_data_age_hours` (default 48) | the run succeeded but WHOOP had nothing new: strap not synced, account de-authorised |

```hcl
alert_email_addresses = ["you@example.com"]   # empty keeps the policies, notifies nobody
```

Design choices:

* **Logs, not a metrics SDK.** The function writes a log line it already writes; Cloud Logging
  does the aggregation. No agent, exporter or client library runs in the function, there is
  nothing to flush before a scale-to-zero shutdown, and the metric definitions live in one
  Terraform file next to the code that feeds them.
* **A contract with a test.** The event and field names are constants in
  `whoop_exporter/observability.py`; `tests/test_terraform.py` parses the Terraform and fails if a
  metric filter or extractor names something the code does not emit. The pipeline's copy of the
  formatter (the Docker image does not contain `whoop_exporter`) is pinned to produce
  byte-identical lines by a parity test.
* **Failures carry the class, not the message.** Exception text can hold URLs and tokens. It
  stays in the traceback of the separate ERROR entry (which Error Reporting groups on), as
  before.
* **A silent run is invisible to a log-based metric.** If Cloud Scheduler is paused or the
  function is deleted nothing is logged, so no alert based on these metrics can fire. Watch the
  Scheduler job's status for that; it is the known gap, not a bug.

## Sample data

No WHOOP account? `whoop_exporter.sample` simulates one. It is a small, seeded model rather than
independent random numbers, so the data behaves like the real thing: a weekly training plan,
strain feeding a training load, HRV falling after hard days and short nights, resting heart rate
moving against HRV, naps after poor sleep, and occasional multi-day illness episodes (lower HRV,
higher RHR, skin temperature and respiratory rate) whose dates are returned as ground truth.

```bash
python -m whoop_exporter.sample --days 90 --seed 1 --out sample.json   # export document
python -m whoop_exporter.sample --days 30 --api-dir ./fake-api          # API-shaped files
python -m whoop_exporter.sample --sample   # regenerate sample_data/whoop_sample_export.json
python -m whoop_exporter.sample --timezone Europe/London --start 2026-03-22 --days 14 \
  --out dst.json                             # an IANA zone: offsets follow its DST rules
```

* `--out` writes the same document the exporter produces (raw records + `summary`), plus a
  `synthetic` block with the seed and illness dates.
* `--api-dir` writes `cycles.json`, `sleep.json`, `recovery_by_cycle.json`, … that the fake WHOOP
  API in `tests/whoop_api.py` can serve (`FakeWhoopApi(data_dir=...)`), so the real client can be
  exercised against any amount of data.
* [`sample_data/whoop_sample_export.json`](sample_data/README.md) is a committed 28-day export
  for demos and the dashboard; a test fails if it drifts from the generator.

The same seed always gives byte-identical output.

## Multi-source schema

`health_pipeline` normalises exports from several wearables into one model, so storage,
dashboards and insights (roadmap items 5, 7, 8) are written once instead of once per vendor.

```bash
python -m health_pipeline \
    --whoop sample_data/whoop_sample_export.json \
    --apple-health tests/fixtures/apple_health/export.xml \
    --oura tests/fixtures/oura/oura_export.json \
    --output unified.json            # add --daily for {day: {source: metrics}}
```

| Record | One per | WHOOP | Apple Health | Oura |
| --- | --- | --- | --- | --- |
| `SleepSession` | sleep or nap | `sleep` | chained `SleepAnalysis` samples | `sleep` periods |
| `DailyRecovery` | day | `recovery` | resting HR, HRV, SpO2 samples | `sleep` + `daily_readiness` + `daily_spo2` |
| `DailyActivity` | day | `cycles` | step and active-energy samples | `daily_activity` |
| `Workout` | session | `workouts` | `<Workout>` | `workout` |

Decisions the schema makes once, for every source:

* **Units and time.** Seconds, kJ, bpm, ms, °C, metres, percent 0–100. Timestamps are
  timezone-aware and keep the wearer's local offset, frozen to a fixed offset so durations across
  a DST change are real elapsed time.
* **Day attribution.** Sleep and recovery belong to the local date you *woke up*, on the clock
  where you woke; activity to the local date it happened. (The legacy WHOOP `summary` keeps keying
  by UTC start date.) [docs/time.md](docs/time.md) covers DST, travel and the date line.
* **No blending.** WHOOP/Oura HRV is RMSSD, Apple Watch HRV is SDNN: different fields
  (`hrv_rmssd_ms`, `hrv_sdnn_ms`). Readiness scores stay per vendor; the daily view puts sources
  side by side rather than averaging them.
* **Apple Health has no "nights" or "days".** The connector streams `export.xml` (constant
  memory, `defusedxml`), chains sleep samples into sessions, keeps the most detailed source when
  iPhone and Watch overlap, and takes the larger device total for steps/energy instead of
  double-counting.
* **One bad record never fails a load.** Malformed records are logged and skipped; an unreadable
  or wrong-type file raises `ConnectorError`.

Adding a source means one `Connector` subclass in `health_pipeline/connectors/` plus fixtures;
see the module docstrings for each vendor's mapping notes.

## DuckDB storage

`health_pipeline.store` keeps every unified record in a local DuckDB file next to the Drive
exports, so history accumulates beyond the rolling `DAYS_BACK` window and can be queried with SQL.
Drive stays the Cloud Function's output; DuckDB is for local runs (it is not deployed).

```bash
python -m health_pipeline --whoop sample_data/whoop_sample_export.json \
    --oura tests/fixtures/oura/oura_export.json --duckdb health.duckdb
# Run it again: every file is reported "skipped (already loaded ...)". --force reloads anyway.

duckdb health.duckdb "SELECT day, readiness_score, strain, sleep_time_asleep_s / 3600 AS sleep_h
                      FROM daily_metrics WHERE source = 'whoop' ORDER BY day DESC LIMIT 7"
```

| Table / view | Key | Notes |
| --- | --- | --- |
| `sleep_sessions`, `workouts` | `(source, source_id)` | instants as UTC `TIMESTAMP` + `*_offset_s`; local `day` materialised |
| `daily_recovery`, `daily_activity` | `(source, day)` | one row per vendor per day |
| `daily_metrics` (view) | `(source, day)` | the flat `--daily` view in SQL: night = longest non-nap sleep |
| `load_runs` | `run_id` | audit log: file, SHA-256, records inserted / updated / unchanged |
| `schema_migrations` | `version` | append-only numbered migrations |

How loads stay safe to repeat:

* **Idempotent upserts.** Each row carries the SHA-256 of its canonical JSON. A reload rewrites
  only rows whose hash changed (WHOOP re-scored a night) and inserts only new keys, so the
  heavily overlapping daily exports converge to their union.
* **Incremental.** Files whose bytes were already loaded are skipped without parsing.
  `whoop.py --incremental` asks the store for its latest WHOOP day and fetches from there minus
  three days of overlap (an empty store falls back to `DAYS_BACK`; a stale one backfills the
  whole gap). Note that the Drive file written by such a run then covers only that window.
* **Atomic.** A load's rows and its `load_runs` entry commit in one transaction; a failed load
  leaves nothing behind and the file is retried next time.
* **Schema drift is caught.** DDL is written out per migration rather than generated, and a
  test fails if a schema dataclass and its table disagree, so changing the model forces a
  migration instead of silently diverging from existing databases.

DuckDB allows one writer per file, which suits a personal cron job; `*.duckdb` is git-ignored.

## Schema versions, upgrades and Parquet

Two versions move together but are independent:

| What | Version | Changed in v2 |
| --- | --- | --- |
| Unified JSON (`--output`, `HealthDataset.to_dict`) | `schema_version: 2` | adds `units` (unit of every numeric field) and `counts` (records per kind). Records are unchanged, so v1 files still load and upgrade losslessly; a v2 file whose `counts` disagree with its records (truncated) is rejected. |
| DuckDB store (`schema_migrations`) | `2` | migration 2 adds the `export_partitions` ledger used by the Parquet export. Existing rows are untouched. |

Opening a store with `HealthStore` applies pending migrations automatically. To do it
deliberately, with a backup first:

```bash
python -m health_pipeline.upgrade --dry-run unified.json health.duckdb   # report only
python -m health_pipeline.upgrade unified.json health.duckdb             # keeps *.v1.bak copies
```

Up-to-date files are never touched, `--no-backup` skips the copy, and a store written by newer
code is refused rather than downgraded.

### Parquet export

```bash
python -m health_pipeline --whoop sample_data/whoop_sample_export.json --duckdb health.duckdb \
    --parquet parquet/            # add --parquet-full to rewrite every partition
```

```text
parquet/_manifest.json
parquet/daily_recovery/source=whoop/month=2026-01/part-0.parquet
parquet/sleep_sessions/source=oura/month=2026-02/part-0.parquet
...
```

* **Partitioned by `source` and `month`**, where the month is the record's attributed local day
  ([docs/time.md](docs/time.md)), so a night and its recovery always share a month. Partition
  columns live in the path only; any Hive-aware reader restores them:
  `SELECT * FROM read_parquet('parquet/daily_recovery/*/*/*.parquet', hive_partitioning = true)`.
* **Incremental.** The ledger remembers each partition's row count and the load run it reflected;
  an export rewrites only partitions that changed (a new row, a re-scored one), are missing, or
  everything with `--parquet-full`. A re-scored record rewrites one file.
* **Crash-safe.** Files are written to a temp name and renamed; the ledger row is committed after
  the rename and `_manifest.json` last, so an interrupted export is finished by the next run.
* **Read back** with `health_pipeline.parquet.read_parquet(dir, sources=..., start=..., end=...)`,
  which prunes partitions by directory name and returns the same `HealthDataset` as the store.

[docs/benchmarks.md](docs/benchmarks.md) measures five years of synthetic data across three
sources (`python -m tools.bench_parquet`): the Parquet export is about 38% of the JSON size, an
unchanged re-export takes tens of milliseconds, and queries over the native DuckDB table remain
faster than over the files, which is why Parquet is the interchange format and not a replacement
for the store.

## Dashboard

[`dashboard/`](dashboard/) is a static React + [Recharts](https://recharts.org/) app that charts
recovery, HRV, resting heart rate, sleep stages and strain from the unified `--daily` view, plots
sleep and strain against recovery, and badges data-quality problems. It
ships with the synthetic sample, so it works with no account and no backend.

```bash
cd dashboard
npm ci
npm run dev        # http://localhost:5173, bundled synthetic sample
npm run build      # static site in dashboard/dist (relative paths: host it anywhere)
```

To look at your own data, produce the daily view and either open it with **Open daily.json…**
(parsed in the browser, never uploaded; select a `quality.json` with it to get its badges) or
point the build at it, with an optional report beside it:

```bash
mkdir -p dashboard/public/local   # git-ignored
python -m health_pipeline --whoop WhoopExport-2026-01-15.json --daily \
    -o dashboard/public/local/daily.json
python -m health_pipeline.quality --whoop WhoopExport-2026-01-15.json --format json \
    -o dashboard/public/local/quality.json
cd dashboard && VITE_DAILY_URL=local/daily.json npm run dev
```

The bundled `daily.json` and `quality.json` in `dashboard/public/data/` are generated from
`sample_data/` and a test fails if either drifts:

```bash
python -m health_pipeline --whoop sample_data/whoop_sample_export.json \
    --daily --output dashboard/public/data/daily.json
python -m health_pipeline.run --data-dir .local-run
cp .local-run/public/data/quality.json dashboard/public/data/
```

Design choices worth knowing:

* **One source at a time.** WHOOP recovery and Oura readiness are each 0–100 but not on the same
  scale, so the dashboard picks a source rather than averaging them. WHOOP's green/yellow/red
  recovery zones are only applied to WHOOP data. HRV is labeled RMSSD or SDNN (Apple Watch), never
  mixed.
* **Lag follows how records are dated.** A sleep and the recovery computed from it are both dated
  by the wake-up ([`docs/time.md`](docs/time.md)), so a night's own recovery is lag 0, the default.
  Day strain builds up during the day, so its default is the next morning, lag 1. Lags count
  calendar days, both ends must be inside the date filter, and Pearson's r is withheld below seven
  pairs.
* **No report is not a clean report.** Badges cover the selected source and dates (feed problems
  such as a stale source always show). With no readable `quality.json` the dashboard says so, and
  the sample's report is never applied to a file you open.
* **Gaps stay gaps.** Days without data are null points on a continuous calendar axis, so an
  unscorable night or a week without the strap shows up as a hole instead of being squeezed out.
  Averages skip missing days rather than counting them as zero.
* **Baseline before filtering.** The 7-day HRV baseline is computed over the whole series and
  then sliced, so the first day of a "7 days" view still has a full week behind it.
* **One y-axis per chart.** Measures with different units (HRV in ms, RHR in bpm) get separate
  charts instead of a dual-axis plot. Every chart has a legend that does not rely on color alone
  and a collapsible data table; colors are CSS variables with a dark-mode set.

The header links to the weekly insight reports at `insights/` (served by nginx in Compose and by
the demo site); set `VITE_INSIGHTS_URL` to point elsewhere, or to `""` to hide the link.

The data layer (`src/data.ts`) is plain TypeScript with no React in it, and is where most of the
tests live. `npm run lint`, `npm run typecheck`, `npm test` and `npm run build` run in CI.

## Weekly insights

`python -m health_pipeline.insights` is the weekly summary job. For each source and ISO week
(Monday to Sunday) it reports each metric's mean, range and change on the previous week, flags
readings that are out of range against the wearer's own trailing baseline, marks possible illness
days, and adds a short narrative. It writes `insights-<week>-<source>.json` and `.md`.

```bash
# From exports (the same flags as python -m health_pipeline):
python -m health_pipeline.insights --whoop sample_data/whoop_sample_export.json -o insights/

# From the DuckDB store, only the latest complete week (what a Monday cron job wants):
python -m health_pipeline.insights --duckdb health.duckdb --latest-complete -o insights/
```

[`sample_data/insights/`](sample_data/insights/) shows the output for the synthetic sample's
illness week (2026-W04). `insights/` at the repo root is git-ignored, because real reports are
personal health data. With the default template narrative the output depends only on the input,
so re-running the job rewrites identical files.

How it decides what to flag:

* **Robust, strictly trailing baseline.** Each day is compared with the **median** of the previous
  28 days that have a value, scaled by the **MAD** (× 1.4826, so it reads like a standard
  deviation). A few sick or odd days in the history barely move a median/MAD baseline, but they
  would widen a mean/SD baseline enough to hide the next spike. The day being scored is never
  part of its own baseline, and flags start only after 7 days of history.
* **Floors on spread.** Each metric has a minimum scale (1 bpm, 0.1 °C, 2 ms, ...), so a resting
  HR that sat on exactly 55 for a week does not turn 57 into a huge z-score.
* **Only adverse directions.** Low HRV, high resting HR, high skin temperature or respiratory
  rate, low SpO2, short sleep. An unusually *good* reading is not an alert. Strain and steps are
  summarised but never flagged, because they are choices, not symptoms.
* **Illness signal = agreement.** One metric out of range (≥ 3 robust SDs by default) is often
  noise. A day counts as a possible illness signal only when **two or more physiological markers**
  are out of range together. On the synthetic sample this finds exactly the generator's
  ground-truth illness days, with no false alarms, and a test pins that.
* **Per source, never blended.** As with the dashboard, WHOOP and Oura get separate baselines and
  separate weekly reports.

**Narratives.** By default (`--narrative template`) the narrative is a set of fixed sentences,
built offline. `--narrative llm` is opt-in. It sends **only the weekly summary** to the Anthropic
Messages API using `ANTHROPIC_API_KEY`: the weekly aggregates plus any flagged readings with their
dates and values (no raw records, profile or ids). The model is set by `--llm-model` or
`INSIGHTS_LLM_MODEL`. The LLM path is guarded:

* The model behind it is reached through a small `LLMClient` protocol (`complete(system,
  prompt) -> str`), so adding another provider means writing one small class.
* **Grounding check.** Every number in the reply must match a number in the facts it was given
  (rounding allowed). A reply that invents a figure ("HRV fell 30%") is thrown away.
* Errors, timeouts, empty replies and replies that fail the grounding check all fall back to the
  template narrative, so the job never fails, or publishes an invented number, because of the LLM.

Tests use a fake client and an injected HTTP `post`, so they never touch the network. These
reports summarise trends against your own baseline. They are not medical advice.

## Data quality

The schema rejects records that are *impossible* (a sleep that ends before it starts, SpO2 above
100 %). `health_pipeline.quality` looks for data that is *possible but suspicious*, or valid
record by record but wrong as a set, and reports it rather than dropping it:

| Check | Severity | Catches |
|---|---|---|
| `implausible_value` | warning | values outside wide bands (resting HR 30–110, RMSSD 5–250 ms, SpO2 ≥ 85 %, ...): unit mix-ups such as a 0–1 fraction stored as a percentage, or kJ converted twice |
| `heart_rate_order` | error | an average heart rate above the maximum (swapped or mis-mapped fields) |
| `sleep_overlap` | error | two sleeps from one source that overlap by more than 5 min: the same night imported twice under new ids, which double-counts it |
| `sleep_duration` | warning | nights under 2 h or over 14 h in bed, naps over 4 h |
| `sleep_stages` | warning | light + deep + REM that disagree with time asleep, or stages that exceed time in bed |
| `workout_duration` | warning | zero-length workouts and ones left running for over 12 h |
| `coverage_gap` | warning | runs of days with no data from a source, one line per gap |
| `stale_source`, `future_record` | error | with `--as-of`: a source with no data for more than N days, records dated after tomorrow |

```bash
python -m health_pipeline.quality --whoop sample_data/whoop_sample_export.json   # Markdown report

# As a gate in a scheduled job: exit 1 on errors, including a feed that went quiet.
python -m health_pipeline.quality --duckdb health.duckdb --as-of today --max-staleness-days 2 \
    --format json -o quality.json
```

Exit codes are 0 (passed), 1 (failed; `--fail-on error|warning|never`, default `error`) and 2
(unreadable input). `python -m health_pipeline.run` also writes the report to
`public/data/quality.json` on every run and logs each issue, but never fails because of one: a
strange night should not stop the dashboard from updating. Gate with the CLI instead.

Design choices:

* **Report, don't drop.** A resting HR of 118 might be a loose strap or a fever. Silently
  discarding it would hide exactly the day the insights job exists to flag, so the record stays
  and the report says why it looks odd.
* **Errors mean "the aggregates are wrong", not "the body is unusual".** Only problems that
  corrupt totals or mean the feed is broken are errors. Unusual physiology is at most a warning.
* **Deterministic.** The checks never read the clock; freshness is checked only against an
  explicit `--as-of`. The same store always gives a byte-identical `quality.json`, so re-runs
  stay no-ops.
* **No false positives on realistic data.** The committed synthetic sample and the Oura and Apple
  Health fixtures produce an empty report, and a test pins that. Thresholds live in
  `QualityOptions` and the `PLAUSIBLE_RANGES` table.

## Cross-source reconciliation

`HealthDataset.daily()` keeps sources side by side, so a night tracked by a WHOOP strap and an
Oura ring has two resting heart rates and two sleep durations. `health_pipeline.reconcile` turns
that into one **best available** value per metric per day, records which source supplied each
one, and flags the days where the devices disagree by more than their normal measurement noise:

```bash
python -m health_pipeline.reconcile \
    --whoop sample_data/whoop_sample_export.json \
    --oura tests/fixtures/oura/oura_export.json \
    --apple-health tests/fixtures/apple_health/export.xml
# 28 days, 3 with several sources, 5 disagreements on 2 days.
# | 2026-01-06 | `steps` | apple_health 9,500 steps, oura 4,300 steps | apple_health | ...

# Trust the ring for sleep and the watch for steps; JSON for a chart; exit 1 on any disagreement.
python -m health_pipeline.reconcile --duckdb health.duckdb \
    --priority whoop,oura,apple_health --prefer sleep=oura --prefer steps=apple_health \
    --format json -o reconciled.json --fail-on-disagreement
```

Each day in the JSON has `values` (flat, ready to chart), `provenance` (metric → source) and
`flags` (metrics whose sources disagree); `disagreements` lists every reported value, the source
that was used, the spread and the allowed tolerance. `python -m health_pipeline.run` publishes it
as `public/data/reconciled.json` and logs disagreements without failing.

Design choices:

* **Pick, never blend.** Every value is one a device actually reported. An average of WHOOP and
  Oura is a number neither measured, and it hides which device was off the wrist.
* **Hypnogram fields travel together.** Time in bed, time asleep, the stages and efficiency form
  the `sleep` group: the first source (by priority) with the night supplies all of them, and a
  stage that source lacks stays empty rather than being borrowed from another device, so the
  stages still add up. Naps form a second group.
* **Three kinds of metric.** *Comparable* ones (resting HR, RMSSD, SpO2, sleep duration and
  efficiency, respiratory rate, steps, total energy, max HR) are picked and cross-checked
  against a tolerance of `max(absolute, relative × value)`, e.g. 5 bpm, or 1 000 steps / 15 %.
  *Source-specific* ones (stage minutes, active energy, skin temperature) are picked but never
  compared, because vendor algorithms differ by design. *Vendor scores* (WHOOP recovery and
  strain, Oura readiness and activity) are left out: a "best" readiness series would silently
  switch scale whenever the preferred device was missing. They stay in the per-source view.
* **Priorities are configurable without dropping data.** A global order plus per-metric or
  per-group overrides (`steps` prefers Apple Health, then Oura, by default); any source an order
  leaves out is tried afterwards, so an incomplete list never loses a value.
* **Deterministic.** Like the quality checks, the output is a pure function of the store and the
  options, so re-runs are byte-identical.

## Development

```bash
pip install -r requirements-dev.txt
ruff check . && ruff format --check .
pytest --cov=whoop_exporter --cov=health_pipeline --cov=main
```

No network access or credentials are needed. CI runs lint and tests on Python 3.11 and 3.12,
`terraform validate`, the dashboard's lint, type-check, tests and build (Node 22), and builds and
smoke-tests the Docker Compose stack. The demo-site workflow builds and checks the site on every
pull request.

### Releasing

Versions follow SemVer and live in `pyproject.toml`, `whoop_exporter.__version__` and the
dashboard's `package.json`/`package-lock.json`. To release, bump all of them, move the
`Unreleased` notes in [CHANGELOG.md](CHANGELOG.md) under a dated `## [X.Y.Z] - YYYY-MM-DD`
heading, merge, then tag `main`:

```bash
python -m tools.release check v1.0.0          # what the workflow checks first
git tag -a v1.0.0 -m "v1.0.0" && git push origin v1.0.0
```

[`release.yml`](.github/workflows/release.yml) refuses a tag that disagrees with any declared
version or has no dated changelog entry, reruns lint and tests, and publishes a GitHub release
with the changelog section as notes, the Cloud Function source zip, the demo site as a tarball
and `SHA256SUMS`.

Two layers of test doubles:

* **Per-test fakes** (`tests/fakes.py`) — route tables for HTTP, Secret Manager and Drive, for
  pinning a single branch.
* **A fake WHOOP API** (`tests/whoop_api.py`) — serves the synthetic fixtures in
  `tests/fixtures/whoop/` ([what's in them](tests/fixtures/whoop/README.md)) with the real
  service's semantics: window filtering, `limit`/`nextToken` pagination, bearer-token checks,
  per-cycle recovery 404s, and refresh-token **rotation** (replaying a used refresh token gets
  `400 invalid_grant`). `tests/test_pipeline_fixtures.py` runs a whole export against it and
  compares the daily summary to a golden file; `tests/test_token_lifecycle.py` covers refresh
  across runs and the local browser OAuth callback.
* **Connector fixtures** (`tests/fixtures/apple_health/`, `tests/fixtures/oura/`) — small,
  hand-written synthetic exports with the awkward cases on purpose (overlapping devices, a
  deleted Oura period, a nap, malformed records, both Apple workout formats);
  `tests/test_connectors.py` pins the exact numbers each connector derives from them.
* **Generated data** (`whoop_exporter.sample`) — `tests/test_sample.py` checks the generator's
  output against the fixtures' shape, its invariants (stages sum to time in bed, contiguous
  cycles, zones sum to workout duration), the relationships it is meant to encode, and runs the
  real client against the fake API serving a generated month.
* **Time properties** (`tests/test_time_properties.py`, Hypothesis) — instants in every IANA zone
  and fixed offset, both folds, and spans chosen to straddle real DST changes: wake-day
  attribution, elapsed durations, and JSON and DuckDB round trips that keep each instant's offset.
  `tests/test_timezones.py` pins the named cases (US fall-back, UK spring-forward, Lord Howe's
  30-minute shift, a red-eye, both directions across the date line).

All fixture data is synthetic. Never add a real export, token or Drive folder id to this
repository.

## Output format

```jsonc
{
  "export_date": "2026-01-15T12:00:00+00:00",
  "period": {"start": "...", "end": "...", "days": 7},
  "profile": {}, "body_measurements": {},
  "cycles": [], "recovery": [], "sleep": [], "workouts": [],
  "summary": {
    "2026-01-14": {
      "strain": 12.3, "recovery_score": 66, "hrv_rmssd_milli": 48.7,
      "resting_heart_rate": 55, "sleep_performance_percentage": 91,
      "total_sleep_time_milli": 28800000,   // time in bed (legacy name)
      "nap_count": 1, "nap_time_milli": 2100000,
      "workouts": [{"sport_name": "running", "strain": 9.1, "zone_durations": {}}]
    }
  }
}
```
