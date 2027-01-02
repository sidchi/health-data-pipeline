# Architecture

health-data-pipeline has two halves that meet at a file format:

* **Collect** (`whoop_exporter`): pull WHOOP data through its OAuth API and write one export
  document per day, from a laptop (`whoop.py`) or a scheduled Cloud Function (`main.py`).
* **Process** (`health_pipeline`): read exports from WHOOP, Apple Health and Oura, normalise them
  into one schema, keep history in DuckDB, and publish a daily view and weekly insight reports
  that the React dashboard and the demo site serve.

The export document is the contract between them, so either half can change, or run somewhere
else, without the other noticing. The diagrams below render on GitHub (Mermaid).

## System overview

```mermaid
flowchart LR
    subgraph sources["Wearable data"]
        whoopapi["WHOOP REST API<br/>(OAuth, rotating refresh tokens)"]
        apple["Apple Health<br/>export.xml"]
        oura["Oura<br/>JSON export"]
    end

    subgraph collect["Collect: whoop_exporter"]
        cli["whoop.py<br/>laptop, browser OAuth"]
        fn["main.py<br/>Cloud Function"]
        client["auth + client<br/>pagination, per-cycle recovery"]
        summary["summary<br/>per-day aggregation"]
    end

    drive[("Google Drive<br/>WhoopExport-YYYY-MM-DD.json")]
    files[("export files")]

    subgraph process["Process: health_pipeline"]
        conn["connectors<br/>whoop / apple_health / oura"]
        schema["unified schema<br/>sleep, recovery, activity, workouts"]
        store[("DuckDB<br/>idempotent upserts, load_runs")]
        insights["insights<br/>median/MAD baselines, flags"]
        quality["quality checks<br/>plausibility, overlaps, gaps, freshness"]
        reconcile["reconciliation<br/>best value per metric, provenance, disagreements"]
    end

    subgraph serve["Serve"]
        daily["public/data/daily.json"]
        reports["public/insights/*.json, *.md"]
        qreport["public/data/quality.json"]
        rreport["public/data/reconciled.json"]
        dash["React + Recharts dashboard"]
    end

    whoopapi --> client
    cli --> client
    fn --> client
    client --> summary
    summary --> drive
    summary --> files
    drive -. download .-> files
    apple --> conn
    oura --> conn
    files --> conn
    conn --> schema --> store
    store --> daily --> dash
    store --> insights --> reports
    store --> quality --> qreport
    store --> reconcile --> rreport
    dash -. link .-> reports
```

## The daily cloud export

Cloud Scheduler calls the function once a day with an OIDC token. WHOOP rotates refresh tokens on
every use, so the function stores the new token as a Secret Manager version **before** doing
anything else; a crash later in the run cannot strand the next one with a spent token.

```mermaid
sequenceDiagram
    autonumber
    participant S as Cloud Scheduler
    participant F as Cloud Function (main.py)
    participant SM as Secret Manager
    participant W as WHOOP API
    participant D as Google Drive

    S->>F: POST (OIDC, function's invoker SA)
    F->>SM: read latest refresh token
    F->>W: refresh_token grant
    W-->>F: access token + NEW refresh token
    F->>SM: add secret version (new refresh token)
    loop each resource, paginated (nextToken)
        F->>W: GET cycles / sleep / workouts / recovery per cycle
        W-->>F: records (404 for an in-progress cycle is skipped)
    end
    F->>F: aggregate per day (summary)
    F->>D: create or replace WhoopExport-YYYY-MM-DD.json
    F-->>S: 200, or 500 so Scheduler retries (no details in the body)
```

## The local pipeline run

`python -m health_pipeline.run` (and so `docker compose up` and the demo build) runs these
steps, each safe to repeat:

```mermaid
flowchart TD
    A["inputs: exports, or the committed synthetic sample"] --> B{"file SHA-256 already<br/>in load_runs?"}
    B -- yes --> C["skip without parsing"]
    B -- no --> D["connector parses and normalises"]
    D --> E["upsert by key; rewrite only rows whose content hash changed<br/>(one transaction with the load_runs entry)"]
    C --> F["read the WHOLE store back"]
    E --> F
    F --> G["daily view → public/data/daily.json"]
    F --> H["weekly summaries → public/insights/"]
    F --> Q["quality checks → public/data/quality.json<br/>(logged, never fatal)"]
    F --> R["reconciliation → public/data/reconciled.json<br/>(disagreements logged, never fatal)"]
    G --> I["atomic replace (temp file + os.replace)"]
    H --> I
    Q --> I
    R --> I
```

Reading the whole store back, rather than this run's files, is what makes runs incremental: a
second export adds to the dashboard instead of replacing it.

## Where it runs

```mermaid
flowchart LR
    subgraph gcp["Google Cloud (Terraform: infra/terraform)"]
        sched["Cloud Scheduler"] --> cf["Cloud Function gen2"]
        cf --> sm["Secret Manager"]
    end
    cf --> gdrive[("Shared Drive folder")]

    subgraph local["Laptop / Docker Compose"]
        pipe["pipeline container<br/>no network, read-only, non-root"] --> vol[("volume: health.duckdb + public/")]
        vol -- "public/ only, read-only" --> nginx["nginx :8080<br/>dashboard + /insights/"]
    end

    subgraph gh["GitHub Actions"]
        ci["CI: lint, tests (3.11, 3.12), terraform validate,<br/>dashboard, compose smoke test"]
        pages["Demo site → GitHub Pages<br/>(synthetic sample only)"]
        deploy["deploy.yml: keyless (WIF) Terraform apply"]
        release["release.yml: tag vX.Y.Z → zip + site"]
    end
    deploy --> gcp
```

## Decisions worth discussing

The choices with the most consequences have their own [decision records](adr/README.md).

| Decision | Why | Trade-off |
| --- | --- | --- |
| Export file as the contract between collecting and processing | Each half is testable alone; the processing half also takes Apple Health and Oura files | Drive holds a rolling window, so history lives in DuckDB, not Drive |
| DuckDB, not a server database | One file, SQL, fast analytics for one person's data; nothing to run | One writer per file: right for a cron job, wrong for multi-user |
| Store is the source of truth for outputs | Incremental runs, and the same bytes from a file or the store (this caught a workout-ordering bug) | Every run re-reads the store, fine at personal-data scale |
| Never blend vendors | WHOOP recovery and Oura readiness are different scales; Apple HRV is SDNN, not RMSSD | Users with two wearables see two series, not one |
| Median/MAD baselines with a two-marker illness rule | A sick week barely moves a median, and one odd reading is usually noise | Needs 7 days of history before flagging anything |
| LLM narrative is optional and grounded | Every number in the reply must appear in the facts, otherwise the template is used | Some reasonable phrasings get rejected; the job never fails because of the LLM |
| Static demo on GitHub Pages | Same build as Compose, no backend, no data beyond the synthetic sample | The demo cannot show live data, by design |
