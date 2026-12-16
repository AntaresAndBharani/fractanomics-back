# Architecture & Infrastructure — `fractanomics-back`

> Canonical system, runtime, cloud infrastructure, and CI/CD delivery documentation for `fractanomics-back` (synchronized under Global Rule 4).

## Overview

`fractanomics-back` is a Python 3.12 + FastAPI market-data and workspace portfolio service for the Fractanomics trading terminal deployed on Google Cloud Run (`europe-west1`). It maintains canonical full-history daily (`1D`) OHLCV snapshots per asset (`US500` via `^GSPC` since 1927, `US100` via `^NDX` since 1985, `XAUUSD` via `GC=F`, `XAGUSD` via `SI=F`, `BTCUSD` via `BTC-USD` + `BTCUSDT`) in Google Cloud Storage, refreshed once daily by a scheduled Cloud Run Job (`00:15 UTC`), and serves cross-device workspace portfolios (`GET` / `PUT /api/v1/portfolio`) backed by GCS `ifGenerationMatch` optimistic concurrency over SHA-256 hashed `X-Portfolio-Key` capability tokens. Chart endpoints read strictly from GCS + in-memory cache and resample `1D` into calendar-aligned `1W`, `2W`, `1M`, `2M`, `3M`, `1Y`, `2Y`, and `3Y` timeframes, while watchlist quotes remain live with automatic failover and stale-on-error resilience.

## View 1 — Runtime & Cloud Infrastructure

```mermaid
flowchart LR
  subgraph Consumers["Callers & Edge Proxy"]
    FrontProxy["fractanomics-front (Nginx /api Reverse Proxy)"]
    DirectClient["Direct HTTPS Caller (/health, /docs, /api/v1/*)"]
    Scheduler["Cloud Scheduler (00:15 UTC Daily)"]
  end

  subgraph CloudRunApi["Cloud Run Service: fractanomics-back-cert / prod"]
    FastAPIApp["FastAPI App (app/main.py + GZip + CORS + 256KiB Cap)"]
    MarketSvc["MarketService (app/services/market_service.py + v1 Read Fallback)"]
    PortfolioSvc["PortfolioService (app/services/portfolio_service.py, Key Hash + CAS)"]
    Cache["TtlStaleCache (app/cache.py, Single-Flight + 24h Stale)"]
    Resampler["Calendar Resampler (app/providers/resample.py, 1D-3Y + Flag Union)"]
    TokenProv["GcsTokenProvider (app/storage/gcs_auth.py, Metadata OAuth)"]
    StoreRead["GcsCandleStore / LocalFileCandleStore (app/storage/candle_store.py)"]
    PortfolioStore["GcsPortfolioStore / LocalFilePortfolioStore (app/storage/portfolio_store.py)"]
  end

  subgraph CloudRunJob["Cloud Run Job: fractanomics-back-sync-cert / prod"]
    SyncCLI["Daily Sync CLI (app/sync.py, schema_version=2 Self-Heal + Gap Check)"]
    QualityMod["Quality & Continuity (app/providers/quality.py, synthetic_ohlc & roll_suspect)"]
    YahooProv["YahooFinanceProvider (app/providers/yahoo.py)"]
    BinanceProv["BinanceProvider (app/providers/binance.py, row 7 Quote Vol)"]
    StoreWrite["GcsCandleStore (Atomic Gzipped JSON Write)"]
  end

  subgraph GCPStorage["Google Cloud Storage (europe-west1)"]
    CandlePrefix["{env}/candles/1D/{SYMBOL}.json.gz"]
    PortfolioPrefix["{portfolio_prefix}/portfolios/{sha256}.json (+ 14d pr-previews TTL)"]
  end

  subgraph Upstreams["External Market Data APIs"]
    YahooAPI["Yahoo Finance v8 Chart API (query1 -> query2)"]
    BinanceAPI["Binance Public REST API (api.binance.com)"]
  end

  FrontProxy -->|"HTTPS /api/* (GZip JSON, X-Portfolio-Key, If-Match, ETag)"| FastAPIApp
  DirectClient -->|"HTTPS (cert verification / OpenAPI)"| FastAPIApp
  FastAPIApp -->|"Async market call"| MarketSvc
  FastAPIApp -->|"Uncached CAS read/write"| PortfolioSvc
  MarketSvc -->|"Quote TTL 30s / Snapshot TTL 10m"| Cache
  MarketSvc -->|"Live watchlist quotes (BTCUSDT primary)"| BinanceProv
  MarketSvc -->|"Live watchlist quotes (^GSPC, ^NDX, GC=F, SI=F, BTC-USD)"| YahooProv
  MarketSvc -->|"Read-only 1D snapshot"| StoreRead
  MarketSvc -->|"In-memory UTC calendar buckets & flag propagation"| Resampler
  MarketSvc -.->|"Read-time flag fallback when schema_version < 2"| QualityMod
  PortfolioSvc -->|"Validate & CAS (ifGenerationMatch)"| PortfolioStore
  StoreRead --> TokenProv
  PortfolioStore --> TokenProv
  StoreRead -->|"HTTPS GET /download alt=media (roles/storage.objectViewer)"| CandlePrefix
  PortfolioStore -->|"HTTPS GET/POST CAS (Conditional roles/storage.objectUser)"| PortfolioPrefix

  Scheduler -->|"OIDC/OAuth POST :run (roles/run.invoker)"| SyncCLI
  SyncCLI -->|"period1/period2 1d backfill or 1mo tail (closed bars only)"| YahooProv
  SyncCLI -->|"BTCUSDT 1d tail (limit=35, closed bars, quote vol)"| BinanceProv
  SyncCLI -->|"Annotate flags, prune unclosed bars, check tail gaps"| QualityMod
  SyncCLI -->|"Atomic gzip upload (roles/storage.objectUser)"| StoreWrite
  StoreWrite -->|"HTTPS POST uploadType=media"| CandlePrefix

  YahooProv -->|"HTTPS GET (8s quote / 30s sync timeout)"| YahooAPI
  BinanceProv -->|"HTTPS GET (8s quote / 30s sync timeout)"| BinanceAPI
```

### System & Infrastructure Inventory

| System | Hosting / Provider | Auth / Secret Names | Guardrails / Notes | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `fractanomics-back-cert` / `fractanomics-back-prod` | Google Cloud Run Service (`europe-west1`, `python:3.12-slim` non-root container) | Public `--allow-unauthenticated`; SA `BACK_RUNTIME_SERVICE_ACCOUNT` (`roles/storage.objectViewer` bucket-wide + conditional `roles/storage.objectUser` on `{cert,prod}/portfolios/` & `pr-previews/`); request capability header `X-Portfolio-Key` *(hashed SHA-256, never logged)*; env vars `APP_ENV`, `CORS_ORIGINS`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `HISTORY_LOCAL_DIR`, `PORTFOLIO_GCS_BUCKET`, `PORTFOLIO_GCS_PREFIX`, `PORTFOLIO_LOCAL_DIR`, `PORTFOLIO_MAX_BYTES`, `HISTORY_CACHE_TTL_SECONDS`, `HISTORY_STALE_AFTER_SECONDS`, `QUOTE_TTL_SECONDS`, `STALE_MAX_AGE_SECONDS`, `LOG_LEVEL` | Scales to zero (`--min-instances=0`), max instances (`3` cert / `5` prod), `GZipMiddleware` before `CORSMiddleware` (`GET`/`PUT`/`OPTIONS`, `expose_headers=["ETag"]`), zero upstream calls on chart requests, streaming `256 KiB` body cap & `Cache-Control: no-store` on portfolios | Serves `/api/v1/markets`, `/api/v1/markets/{symbol}/candles`, and `/api/v1/portfolio` |
| `fractanomics-back-sync-cert` / `fractanomics-back-sync-prod` | Google Cloud Run Job (`europe-west1`, same immutable image, `python -m app.sync`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT` (`roles/storage.objectUser` + `roles/run.invoker`); env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_HTTP_TIMEOUT_SECONDS` | `300s` task timeout, `2` retries, sequential symbol sync, closed-bar enforcement, pre-1962 zero-OHL sanitization, `synthetic_ohlc` / `roll_suspect` flagging, stitch-boundary tail gap escalation, `schema_version=2` & coarse-snapshot self-heal | Performs full `1D` backfill, self-healing gap recovery, and daily incremental merges into GCS |
| `fractanomics-sync-cert-daily` / `fractanomics-sync-prod-daily` | Google Cloud Scheduler (`europe-west1`) | OAuth2 token generated as `SYNC_RUNNER_SERVICE_ACCOUNT` | Runs daily at `15 0 * * *` (`UTC`) against Cloud Run Jobs `:run` API | Triggers daily `1D` history refresh automatically |
| `fractanomics-market-data-<project>` | Google Cloud Storage (`europe-west1`) | IAM via GCE Metadata Server (`GcsTokenProvider` token cache; optional local `GCS_ACCESS_TOKEN` or `HISTORY_LOCAL_DIR` / `PORTFOLIO_LOCAL_DIR`) | Uniform bucket-level access + public-access-prevention; isolated `cert/`, `prod/`, and `pr-previews/` prefixes (14-day delete lifecycle on `pr-previews/`); `ifGenerationMatch` optimistic concurrency for portfolios; shared runtime SA isolated between `cert` and `prod` by Cloud Run `PORTFOLIO_GCS_PREFIX` | Persists canonical `1D` OHLCV snapshots and SHA-256 keyed workspace portfolio JSON documents |
| In-Memory `TtlStaleCache` & Derived Cache | Process memory inside Cloud Run container | None | Used strictly for quotes (`30s` TTL) & `1D` candle snapshots (`600s` TTL, `24h` stale-on-error); **bypassed for portfolios** so multi-instance reads stay strongly consistent | Eliminates repeated GCS candle reads and enables sub-millisecond `1D`–`3Y` resampling |
| Yahoo Finance v8 Chart API | External public HTTP API (`query1.finance.yahoo.com`, `query2.finance.yahoo.com`, `fc.yahoo.com`) | None (keyless public endpoint) | `Mozilla/5.0` UA + `query1` -> `query2` failover + `fc.yahoo.com` cookie/crumb retry on `401`/`429`; closed-bar filtering; tags `synthetic_ohlc` | Watchlist quotes (`^GSPC`, `^NDX`, `GC=F`, `SI=F`, fallback `BTC-USD`) and full closed-bar daily sync history |
| Binance Public REST API | External public HTTP API (`api.binance.com`) | None (keyless public endpoint) | `europe-west1` avoids US IP restrictions; automatic Yahoo `BTC-USD` failover on HTTP != 200/timeout; filters unclosed klines and reads USDT quote volume | Live `BTCUSD` (`BTCUSDT`) watchlist quote and closed-bar 35-day daily tail reconciliation |

### Functionality → System Call Matrix

| Functionality / User Flow | Entry Point | Target System | When Called / Trigger | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Service health & smoke probe | `health` / `api_health` ([`app/main.py`](../app/main.py)) | FastAPI process | `GET /health` or `GET /api/v1/health` (Cloud Run, CI smoke tests, Nginx probe) | Confirms container readiness and active environment (`local`, `cert`, `prod`) |
| Core watchlist quote summary | `list_markets` -> `MarketService.get_markets_summary` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance & Yahoo Finance APIs | `GET /api/v1/markets` (initial terminal load & 60s watchlist refresh) | Returns live normalized price, change, and `%` change for all 5 instruments concurrently |
| Full-history OHLCV chart series (`1D`–`3Y`) | `get_market_candles` -> `MarketService.get_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> `GcsCandleStore` / `LocalFileCandleStore` + `resample_daily_candles` | `GET /api/v1/markets/{symbol}/candles?interval=...` (default `1D`) | Serves compressed `1D` or calendar-resampled `1W`–`3Y` candles with propagated `flags` and zero upstream calls |
| Workspace portfolio load | `get_portfolio` -> `PortfolioService.get_portfolio` ([`app/main.py`](../app/main.py), [`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `GET /api/v1/portfolio` (`X-Portfolio-Key` header) on Terminal load or device pairing | Validates key entropy, derives SHA-256 object key, and returns stored intervals with `ETag` (`Cache-Control: no-store`) |
| Workspace portfolio conditional save | `put_portfolio` -> `PortfolioService.save_portfolio` ([`app/main.py`](../app/main.py), [`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `PUT /api/v1/portfolio` (`X-Portfolio-Key` + `If-Match`) on portfolio add/edit/close/delete/restore | Enforces `256 KiB` streaming cap, validates non-overlapping interval invariants, and performs `ifGenerationMatch` CAS write (`409` on conflict) |
| Daily history backfill, gap recovery & sync | `sync_all_instruments` ([`app/sync.py`](../app/sync.py)) | `YahooFinanceProvider` + `BinanceProvider` + `quality.py` -> `GcsCandleStore` (`schema_version=2`) | Cloud Scheduler (`00:15 UTC` daily), post-deploy workflow step, or `python -m app.sync` | Backfills full `1D` history and enforces closed bars, quote volume, and quality flags |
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

  Bootstrap -->|"Provisions IAM/WIF, AR, GCS Bucket + Lifecycle, Runtime SAs & Vars"| WIF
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
  Preview -->|"Deploy pr-N (HISTORY=cert, PORTFOLIO=pr-previews/pr-N)"| RunCert
  DeployCert -->|"Deploy service (PORTFOLIO=cert), sync job, 00:15 UTC scheduler & run backfill"| RunCert
  PromoteProd -->|"Promote service (PORTFOLIO=prod), sync job, 00:15 UTC scheduler & run backfill"| RunProd
  RunCert -->|"cert/candles/* & cert/portfolios/* & pr-previews/*"| GCS
  RunProd -->|"prod/candles/* & prod/portfolios/*"| GCS
```

### Automation & Pipeline Matrix

| Workflow / Script | Trigger / Schedule | External Systems Called | Purpose |
| :--- | :--- | :--- | :--- |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (`CI`) | `pull_request` (`main`), `push` (`main`), `workflow_dispatch` | GitHub Actions, PyPI (cached pip), local Docker build | Enforces `ruff`, `mypy`, `pytest`, bootstrap script syntax/dry-run, and Docker build |
| [`.github/workflows/pr-preview.yml`](../.github/workflows/pr-preview.yml) | `pull_request` (`opened`, `synchronize`, `reopened`, same-repo only) | GCP WIF, Artifact Registry, Cloud Run `fractanomics-back-cert` (`cert` candles + isolated `pr-previews/pr-N` portfolios), GitHub PR Comments API | Deploys zero-traffic `--tag pr-N` preview, verifies `/health`, `/api/v1/health`, and read-only `/api/v1/portfolio` `400`, and posts preview URL |
| [`.github/workflows/pr-preview-cleanup.yml`](../.github/workflows/pr-preview-cleanup.yml) | `pull_request` (`closed`, same-repo only) | GCP WIF, Cloud Run, GitHub PR Comments API | Removes `pr-N` Cloud Run traffic tag when the PR closes (objects under `pr-previews/` auto-expire after 14d via GCS lifecycle) |
| [`.github/workflows/deploy-cert.yml`](../.github/workflows/deploy-cert.yml) | `push` (`main`), `workflow_dispatch` (env: `cert`) | GCP WIF, Artifact Registry, Cloud Run Service & Job (`cert`), Cloud Scheduler (`15 0 * * *` UTC), GCS | Builds `@sha256` digest, deploys `fractanomics-back-cert` (`PORTFOLIO_GCS_PREFIX=cert`), verifies health & read-only portfolio route, updates `fractanomics-back-sync-cert`, and runs backfill |
| [`.github/workflows/promote-prod.yml`](../.github/workflows/promote-prod.yml) | `workflow_dispatch` (env: `prod` manual approval) | GCP WIF, Artifact Registry, Cloud Run Service & Job (`prod`), Cloud Scheduler (`15 0 * * *` UTC), GCS | Promotes verified `cert` digest to `prod` (`PORTFOLIO_GCS_PREFIX=prod`) with zero rebuild, verifies health & read-only portfolio route, and executes sync |
| [`infra/bootstrap-gcp-github.sh`](../infra/bootstrap-gcp-github.sh) & [`infra/bootstrap-gcp-github.ps1`](../infra/bootstrap-gcp-github.ps1) | Manual operator run (`gcloud` + `gh`, zero `jq`) | GCP APIs (`run`, `artifactregistry`, `storage`, `cloudscheduler`, `iam`, `iamcredentials`, `cloudresourcemanager`), GitHub REST API (`environments`, `variables`, `rulesets`) | Idempotently bootstraps GCP + GitHub trunk infra, GCS bucket + 14d `pr-previews/` lifecycle, bucket-wide `objectViewer` + conditional portfolio `objectUser` IAM for runtime SA, sync SA, and backend repo vars |
