# Architecture & Infrastructure — `fractanomics-back`

> Canonical system, runtime, cloud infrastructure, and CI/CD delivery documentation for `fractanomics-back` (synchronized under Global Rule 4).

## Overview

`fractanomics-back` is a Python 3.12 + FastAPI market-data service for the Fractanomics trading terminal deployed on Google Cloud Run (`europe-west1`). It maintains canonical full-history daily (`1D`) OHLCV snapshots per asset (`US500` via `^GSPC` since 1927, `US100` via `^NDX` since 1985, `XAUUSD` via `GC=F`, `XAGUSD` via `SI=F`, `BTCUSD` via `BTC-USD` + `BTCUSDT`) in Google Cloud Storage, refreshed once daily by a scheduled Cloud Run Job (`00:15 UTC`). Chart endpoints read strictly from GCS + in-memory cache and resample `1D` into calendar-aligned `1W`, `2W`, `1M`, `2M`, `3M`, `1Y`, `2Y`, and `3Y` timeframes, while watchlist quotes remain live with automatic failover and stale-on-error resilience.

## View 1 — Runtime & Cloud Infrastructure

```mermaid
flowchart LR
  subgraph Consumers["Callers & Edge Proxy"]
    FrontProxy["fractanomics-front (Nginx /api Reverse Proxy)"]
    DirectClient["Direct HTTPS Caller (/health, /docs, /api/v1/*)"]
    Scheduler["Cloud Scheduler (00:15 UTC Daily)"]
  end

  subgraph CloudRunApi["Cloud Run Service: fractanomics-back-cert / prod"]
    FastAPIApp["FastAPI App (app/main.py + GZip + CORS)"]
    MarketSvc["MarketService (app/services/market_service.py + v1 Read Fallback)"]
    Cache["TtlStaleCache (app/cache.py, Single-Flight + 24h Stale)"]
    Resampler["Calendar Resampler (app/providers/resample.py, 1D-3Y + Flag Union)"]
    StoreRead["GcsCandleStore / LocalFileCandleStore (app/storage/candle_store.py)"]
  end

  subgraph CloudRunJob["Cloud Run Job: fractanomics-back-sync-cert / prod"]
    SyncCLI["Daily Sync CLI (app/sync.py, schema_version=2 Self-Heal + Gap Check)"]
    QualityMod["Quality & Continuity (app/providers/quality.py, synthetic_ohlc & roll_suspect)"]
    YahooProv["YahooFinanceProvider (app/providers/yahoo.py)"]
    BinanceProv["BinanceProvider (app/providers/binance.py, row 7 Quote Vol)"]
    StoreWrite["GcsCandleStore (Atomic Gzipped JSON Write)"]
  end

  subgraph GCPStorage["Google Cloud Storage (europe-west1)"]
    Bucket["Bucket: fractanomics-market-data-* ({env}/candles/1D/{SYMBOL}.json.gz)"]
  end

  subgraph Upstreams["External Market Data APIs"]
    YahooAPI["Yahoo Finance v8 Chart API (query1 -> query2)"]
    BinanceAPI["Binance Public REST API (api.binance.com)"]
  end

  FrontProxy -->|"HTTPS /api/* (GZip JSON)"| FastAPIApp
  DirectClient -->|"HTTPS (cert verification / OpenAPI)"| FastAPIApp
  FastAPIApp -->|"Async service call"| MarketSvc
  MarketSvc -->|"Quote TTL 30s / Snapshot TTL 10m"| Cache
  MarketSvc -->|"Live watchlist quotes (BTCUSDT primary)"| BinanceProv
  MarketSvc -->|"Live watchlist quotes (^GSPC, ^NDX, GC=F, SI=F, BTC-USD)"| YahooProv
  MarketSvc -->|"Read-only 1D snapshot"| StoreRead
  MarketSvc -->|"In-memory UTC calendar buckets & flag propagation"| Resampler
  MarketSvc -.->|"Read-time flag fallback when schema_version < 2"| QualityMod
  StoreRead -->|"HTTPS GET /download alt=media (roles/storage.objectViewer)"| Bucket

  Scheduler -->|"OIDC/OAuth POST :run (roles/run.invoker)"| SyncCLI
  SyncCLI -->|"period1/period2 1d backfill or 1mo tail (closed bars only)"| YahooProv
  SyncCLI -->|"BTCUSDT 1d tail (limit=35, closed bars, quote vol)"| BinanceProv
  SyncCLI -->|"Annotate flags, prune unclosed bars, check tail gaps"| QualityMod
  SyncCLI -->|"Atomic gzip upload (roles/storage.objectUser)"| StoreWrite
  StoreWrite -->|"HTTPS POST uploadType=media"| Bucket

  YahooProv -->|"HTTPS GET (8s quote / 30s sync timeout)"| YahooAPI
  BinanceProv -->|"HTTPS GET (8s quote / 30s sync timeout)"| BinanceAPI
```

### System & Infrastructure Inventory

| System | Hosting / Provider | Auth / Secret Names | Guardrails / Notes | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `fractanomics-back-cert` / `fractanomics-back-prod` | Google Cloud Run Service (`europe-west1`, `python:3.12-slim` non-root container) | Public `--allow-unauthenticated`; SA `BACK_RUNTIME_SERVICE_ACCOUNT` (`roles/storage.objectViewer`); env vars `APP_ENV`, `CORS_ORIGINS`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `HISTORY_LOCAL_DIR`, `HISTORY_CACHE_TTL_SECONDS`, `HISTORY_STALE_AFTER_SECONDS`, `QUOTE_TTL_SECONDS`, `STALE_MAX_AGE_SECONDS`, `LOG_LEVEL` | Scales to zero (`--min-instances=0`), max instances (`3` cert / `5` prod), `GZipMiddleware` before `CORSMiddleware`, zero upstream calls on chart requests, read-time flag enrichment for `schema_version < 2` | Serves `/api/v1/markets` live quotes and `/api/v1/markets/{symbol}/candles` (`1D`–`3Y`, including `Candle.flags`) |
| `fractanomics-back-sync-cert` / `fractanomics-back-sync-prod` | Google Cloud Run Job (`europe-west1`, same immutable image, `python -m app.sync`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT` (`roles/storage.objectUser` + `roles/run.invoker`); env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_HTTP_TIMEOUT_SECONDS` | `300s` task timeout, `2` retries, sequential symbol sync, closed-bar enforcement, pre-1962 zero-OHL sanitization, `synthetic_ohlc` / `roll_suspect` flagging, stitch-boundary tail gap escalation (`>2d` 7-day crypto, `>7d` 5-day markets), `schema_version=2` & coarse-snapshot self-heal | Performs one-time `period1`/`period2` full `1D` backfill, self-healing gap recovery, and daily incremental merges into GCS |
| `fractanomics-sync-cert-daily` / `fractanomics-sync-prod-daily` | Google Cloud Scheduler (`europe-west1`) | OAuth2 token generated as `SYNC_RUNNER_SERVICE_ACCOUNT` | Runs daily at `15 0 * * *` (`UTC`) against Cloud Run Jobs `:run` API | Triggers daily `1D` history refresh automatically |
| `fractanomics-market-data-<project>` | Google Cloud Storage (`europe-west1`) | IAM via GCE Metadata Server (`metadata.google.internal` token cache; optional local `GCS_ACCESS_TOKEN` or `HISTORY_LOCAL_DIR`) | Uniform bucket-level access + public-access-prevention; isolated `cert/` and `prod/` prefixes; pure async `httpx` JSON API client (`/download/storage/v1/b/...`, `schema_version=2` snapshots) | Persists canonical full-history `1D` OHLCV snapshots and bar-quality flags across cold starts |
| In-Memory `TtlStaleCache` & Derived Cache | Process memory inside Cloud Run container | None | Per-key `asyncio.Lock` single-flight; `30s` quote TTL, `600s` GCS snapshot TTL, `24h` stale-on-error window, `36h` snapshot age warning threshold; derived cache keyed by `(symbol, interval, schema_version, synced_at, count, last_time)` | Eliminates repeated GCS reads and enables sub-millisecond `1D`–`3Y` resampling |
| Yahoo Finance v8 Chart API | External public HTTP API (`query1.finance.yahoo.com`, `query2.finance.yahoo.com`, `fc.yahoo.com`) | None (keyless public endpoint) | `Mozilla/5.0` UA + `query1` -> `query2` failover + `fc.yahoo.com` cookie/crumb retry on `401`/`429`; `1d` via explicit `period1`/`period2` (full) or `range=1mo` (incremental); excludes unclosed sessions via `currentTradingPeriod.regular` or UTC-day fallback; tags `synthetic_ohlc` | Watchlist quotes (`^GSPC`, `^NDX`, `GC=F`, `SI=F`, fallback `BTC-USD`) and full closed-bar daily sync history |
| Binance Public REST API | External public HTTP API (`api.binance.com`) | None (keyless public endpoint) | `europe-west1` avoids US IP restrictions; automatic Yahoo `BTC-USD` failover on HTTP != 200/timeout; filters unclosed klines (`closeTime row[6] >= now`) and reads USDT quote volume (`row[7]`) matching Yahoo USD scale | Live `BTCUSD` (`BTCUSDT`) watchlist quote and closed-bar 35-day daily tail reconciliation |

### Functionality → System Call Matrix

| Functionality / User Flow | Entry Point | Target System | When Called / Trigger | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Service health & smoke probe | `health` / `api_health` ([`app/main.py`](../app/main.py)) | FastAPI process | `GET /health` or `GET /api/v1/health` (Cloud Run, CI smoke tests, Nginx probe) | Confirms container readiness and active environment (`local`, `cert`, `prod`) |
| Core watchlist quote summary | `list_markets` -> `MarketService.get_markets_summary` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance & Yahoo Finance APIs | `GET /api/v1/markets` (initial terminal load & 60s watchlist refresh) | Returns live normalized price, change, and `%` change for all 5 instruments concurrently |
| Full-history OHLCV chart series (`1D`–`3Y`) | `get_market_candles` -> `MarketService.get_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> `GcsCandleStore` / `LocalFileCandleStore` + `annotate_daily_candles` (if v1) + `resample_daily_candles` | `GET /api/v1/markets/{symbol}/candles?interval=...` (default `1D`) | Serves compressed `1D` or calendar-resampled `1W`–`3Y` candles with propagated `flags` (`synthetic_ohlc`, `roll_suspect`) and zero upstream calls |
| Daily history backfill, gap recovery & sync | `sync_all_instruments` ([`app/sync.py`](../app/sync.py)) | `YahooFinanceProvider` + `BinanceProvider` + `quality.py` -> `GcsCandleStore` (`schema_version=2`) | Cloud Scheduler (`00:15 UTC` daily), post-deploy workflow step, or `python -m app.sync` | Backfills full `1D` history on first run, `schema_version < 2`, coarse snapshots, or stitch-boundary gaps; enforces closed bars, quote volume, and quality flags |
| BTCUSD live failover & history continuity | `MarketService._load_quote` & `sync_instrument` ([`app/sync.py`](../app/sync.py)) | `BinanceProvider` <-> `YahooFinanceProvider` (`BTC-USD`) | Whenever Binance returns HTTP != 200, HTTP 451 geo-block, or timeout | Preserves live `BTCUSD` quotes and 2014–present daily history seamlessly |

## View 2 — Delivery & Dev/AI Automation Infrastructure

```mermaid
flowchart LR
  subgraph Repo["GitHub Repository (SHA-256 Git + Trunk Protection)"]
    PR["Pull Request -> main"]
    Merge["Squash Merge to main"]
    ManualProd["Manual workflow_dispatch (prod gate)"]
    Bootstrap["Local Runbook: bootstrap-gcp-github (.sh / .ps1)"]
  end

  subgraph Workflows["GitHub Actions (actions/checkout@v7)"]
    CI["ci.yml (ruff, mypy, pytest, docker build)"]
    Preview["pr-preview.yml (--no-traffic --tag pr-N)"]
    Cleanup["pr-preview-cleanup.yml (--remove-tags pr-N)"]
    DeployCert["deploy-cert.yml (env: cert)"]
    PromoteProd["promote-prod.yml (env: prod)"]
  end

  subgraph GCP["Google Cloud Platform (europe-west1)"]
    WIF["Workload Identity Federation (github-actions / github-oidc)"]
    AR["Artifact Registry (fractanomics/fractanomics-back)"]
    GCS["GCS Bucket (fractanomics-market-data-*)"]
    RunCert["Cloud Run Service + Sync Job + Scheduler (cert)"]
    RunProd["Cloud Run Service + Sync Job + Scheduler (prod)"]
  end

  Bootstrap -->|"Provisions IAM/WIF, AR, GCS Bucket, Runtime SAs & Vars"| WIF
  Bootstrap -->|"Creates cert/prod envs & ruleset"| Repo
  PR -->|"Required status check: CI"| CI
  PR -->|"Same-repo PRs only"| Preview
  PR -->|"On PR close"| Cleanup
  Merge -->|"Immutable @sha256 digest"| DeployCert
  ManualProd -->|"Zero-rebuild digest promotion"| PromoteProd
  Preview -->|"OIDC token exchange"| WIF
  DeployCert -->|"OIDC token exchange"| WIF
  PromoteProd -->|"OIDC token exchange"| WIF
  WIF -->|"Push/verify image"| AR
  Preview -->|"Deploy tagged revision reading cert GCS"| RunCert
  DeployCert -->|"Deploy service, sync job, 00:15 UTC scheduler & run backfill"| RunCert
  PromoteProd -->|"Promote service, sync job, 00:15 UTC scheduler & run backfill"| RunProd
  RunCert -->|"cert/candles/1D/*.json.gz"| GCS
  RunProd -->|"prod/candles/1D/*.json.gz"| GCS
```

### Automation & Pipeline Matrix

| Workflow / Script | Trigger / Schedule | External Systems Called | Purpose |
| :--- | :--- | :--- | :--- |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (`CI`) | `pull_request` (`main`), `push` (`main`), `workflow_dispatch` | GitHub Actions, PyPI (cached pip), local Docker build | Enforces `ruff`, `mypy`, `pytest`, bootstrap script syntax/dry-run, and Docker build |
| [`.github/workflows/pr-preview.yml`](../.github/workflows/pr-preview.yml) | `pull_request` (`opened`, `synchronize`, `reopened`, same-repo only) | GCP WIF, Artifact Registry, Cloud Run `fractanomics-back-cert` (`cert` GCS prefix), GitHub PR Comments API | Deploys zero-traffic `--tag pr-N` preview, verifies JSON `/health` + `/api/v1/health`, and posts preview URL |
| [`.github/workflows/pr-preview-cleanup.yml`](../.github/workflows/pr-preview-cleanup.yml) | `pull_request` (`closed`, same-repo only) | GCP WIF, Cloud Run, GitHub PR Comments API | Removes `pr-N` Cloud Run traffic tag when the PR closes |
| [`.github/workflows/deploy-cert.yml`](../.github/workflows/deploy-cert.yml) | `push` (`main`), `workflow_dispatch` (env: `cert`) | GCP WIF, Artifact Registry, Cloud Run Service & Job (`cert`), Cloud Scheduler (`15 0 * * *` UTC), GCS | Builds `@sha256` digest, deploys `fractanomics-back-cert`, updates `fractanomics-back-sync-cert`, upserts scheduler, runs initial backfill, and verifies `1D` candles |
| [`.github/workflows/promote-prod.yml`](../.github/workflows/promote-prod.yml) | `workflow_dispatch` (env: `prod` manual approval) | GCP WIF, Artifact Registry, Cloud Run Service & Job (`prod`), Cloud Scheduler (`15 0 * * *` UTC), GCS | Promotes verified `cert` digest to `prod` service & sync job with zero rebuild, upserts scheduler, and executes backfill |
| [`infra/bootstrap-gcp-github.sh`](../infra/bootstrap-gcp-github.sh) & [`infra/bootstrap-gcp-github.ps1`](../infra/bootstrap-gcp-github.ps1) | Manual operator run (`gcloud` + `gh`, zero `jq`) | GCP APIs (`run`, `artifactregistry`, `storage`, `cloudscheduler`, `iam`, `iamcredentials`, `cloudresourcemanager`), GitHub REST API (`environments`, `variables`, `rulesets`) | Idempotently bootstraps GCP + GitHub trunk infra, GCS 1D bucket, least-privilege runtime/sync SAs, and backend repo vars |
