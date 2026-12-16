# Architecture & Infrastructure — `fractanomics-back`

> Canonical system, runtime, cloud infrastructure, and CI/CD delivery documentation for `fractanomics-back` (synchronized under Global Rule 4).

## Overview

`fractanomics-back` is a Python 3.12 + FastAPI market-data, asset-discovery, and workspace portfolio service for the Fractanomics trading terminal deployed on Google Cloud Run (`europe-west1`). It maintains canonical full-history daily (`1D`) OHLCV snapshots across **108 curated instruments** (24 global indices incl. `IBEX35` and China indices, 25 commodity continuous futures incl. Natural Gas `NG=F`, 22 cryptocurrencies, 24 US/UCITS ETFs, and 13 crypto ETFs/ETPs) in Google Cloud Storage, refreshed once daily via a bounded-concurrency Cloud Run Job (`00:15 UTC`), and serves cross-device workspace portfolios & synced watchlists (`GET` / `PUT /api/v1/portfolio`) backed by GCS `ifGenerationMatch` optimistic concurrency over SHA-256 hashed `X-Portfolio-Key` capability tokens. Curated chart endpoints read strictly from GCS + bounded LRU in-memory caches and resample `1D` into calendar-aligned `1W`–`3Y` timeframes, while live search (`/api/v1/markets/search`) and lazy on-demand `1D` snapshots (`{prefix}/candles-ondemand/1D/`) expand discovery across all eligible Yahoo Finance & Binance instruments without API keys.

## View 1 — Runtime & Cloud Infrastructure

```mermaid
flowchart LR
  subgraph Consumers["Callers & Edge Proxy"]
    FrontProxy["fractanomics-front (Nginx /api Reverse Proxy)"]
    DirectClient["Direct HTTPS Caller (/health, /docs, /api/v1/*)"]
    Scheduler["Cloud Scheduler (00:15 UTC Daily)"]
  end

  subgraph CloudRunApi["Cloud Run Service: fractanomics-back-cert / prod (1Gi)"]
    FastAPIApp["FastAPI App (app/main.py + GZip + CORS + 256KiB Cap)"]
    MarketSvc["MarketService (catalog, scoped quotes, search, lazy on-demand)"]
    PortfolioSvc["PortfolioService (app/services/portfolio_service.py, Key Hash + CAS)"]
    Cache["Bounded LRU TtlStaleCache & _DerivedCache (app/cache.py)"]
    Resampler["Calendar Resampler (app/providers/resample.py, 1D-3Y + Flag Union)"]
    TokenProv["GcsTokenProvider (app/storage/gcs_auth.py, Metadata OAuth)"]
    StoreCurated["GcsCandleStore / LocalFileCandleStore (candles/1D)"]
    StoreOnDemand["GcsCandleStore / LocalFileCandleStore (candles-ondemand/1D)"]
    PortfolioStore["GcsPortfolioStore / LocalFilePortfolioStore (portfolios)"]
  end

  subgraph CloudRunJob["Cloud Run Job: fractanomics-back-sync-cert / prod (1Gi, 900s)"]
    SyncCLI["Daily Sync CLI (app/sync.py, Semaphore=6, Split Self-Heal)"]
    QualityMod["Quality & Continuity (app/providers/quality.py, 12d Holiday + Split Check)"]
    YahooProv["YahooFinanceProvider (Local TZ Align, Search, Crumb Retry)"]
    BinanceProv["BinanceProvider (api -> data-api.binance.vision, Batch 24hr + exchangeInfo)"]
    StoreWrite["GcsCandleStore (Atomic Gzipped JSON Write)"]
  end

  subgraph GCPStorage["Google Cloud Storage (europe-west1)"]
    CandlePrefix["{env}/candles/1D/{SYMBOL}.json.gz"]
    OnDemandPrefix["{ondemand_prefix}/candles-ondemand/1D/{SYMBOL}.json.gz (+ 30d TTL)"]
    PortfolioPrefix["{portfolio_prefix}/portfolios/{sha256}.json (+ 14d pr-previews TTL)"]
  end

  subgraph Upstreams["External Keyless Market Data APIs"]
    YahooAPI["Yahoo Finance API (query1 -> query2 + fc.yahoo.com)"]
    BinanceAPI["Binance Public REST API (api.binance.com -> data-api.binance.vision)"]
  end

  FrontProxy -->|"HTTPS /api/* (GZip JSON, X-Portfolio-Key, If-Match, ETag)"| FastAPIApp
  DirectClient -->|"HTTPS (/catalog, /search, /markets, /candles, /portfolio)"| FastAPIApp
  FastAPIApp -->|"Catalog / Quotes / Search / Candles"| MarketSvc
  FastAPIApp -->|"Uncached CAS read/write"| PortfolioSvc
  MarketSvc -->|"Quote 60s / Snapshot 10m / Search 5m / Binance Pairs 6h"| Cache
  MarketSvc -->|"Batch 24hr & SPOT exchangeInfo"| BinanceProv
  MarketSvc -->|"Semaphore-bounded quotes, search & on-demand 1D"| YahooProv
  MarketSvc -->|"Curated read-only 1D snapshot"| StoreCurated
  MarketSvc -->|"Lazy on-demand 1D read/best-effort write"| StoreOnDemand
  MarketSvc -->|"In-memory UTC calendar buckets & flag propagation"| Resampler
  MarketSvc -.->|"Read-time flag fallback when schema_version < 2"| QualityMod
  PortfolioSvc -->|"Validate & CAS (ifGenerationMatch)"| PortfolioStore
  StoreCurated --> TokenProv
  StoreOnDemand --> TokenProv
  PortfolioStore --> TokenProv
  StoreCurated -->|"HTTPS GET /download alt=media"| CandlePrefix
  StoreOnDemand -->|"HTTPS GET/POST (in-memory fallback on 403)"| OnDemandPrefix
  PortfolioStore -->|"HTTPS GET/POST CAS (Conditional roles/storage.objectUser)"| PortfolioPrefix

  Scheduler -->|"OIDC/OAuth POST :run (roles/run.invoker)"| SyncCLI
  SyncCLI -->|"Concurrent period1/period2 1d backfill or 1mo tail"| YahooProv
  SyncCLI -->|"Crypto 1d tail (limit=35, closed bars, quote vol)"| BinanceProv
  SyncCLI -->|"Annotate flags, prune unclosed bars, check gaps & splits"| QualityMod
  SyncCLI -->|"Atomic gzip upload (roles/storage.objectUser)"| StoreWrite
  StoreWrite -->|"HTTPS POST uploadType=media"| CandlePrefix

  YahooProv -->|"HTTPS GET (8s quote / 15s on-demand / 30s sync)"| YahooAPI
  BinanceProv -->|"HTTPS GET (mirror failover)"| BinanceAPI
```

### System & Infrastructure Inventory

| System | Hosting / Provider | Auth / Secret Names | Guardrails / Notes | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `fractanomics-back-cert` / `fractanomics-back-prod` | Google Cloud Run Service (`europe-west1`, `1Gi` RAM, `python:3.12-slim` non-root container) | Public `--allow-unauthenticated`; SA `BACK_RUNTIME_SERVICE_ACCOUNT` (`roles/storage.objectViewer` bucket-wide + conditional `roles/storage.objectUser` on `{cert,prod}/portfolios/`, `{cert,prod}/candles-ondemand/`, & `pr-previews/`); request capability header `X-Portfolio-Key` *(hashed SHA-256, never logged)*; env vars `APP_ENV`, `CORS_ORIGINS`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `HISTORY_LOCAL_DIR`, `ONDEMAND_GCS_PREFIX`, `ONDEMAND_HISTORY_TTL_SECONDS`, `ONDEMAND_HTTP_TIMEOUT_SECONDS`, `PORTFOLIO_GCS_BUCKET`, `PORTFOLIO_GCS_PREFIX`, `PORTFOLIO_LOCAL_DIR`, `PORTFOLIO_MAX_BYTES`, `QUOTE_TTL_SECONDS`, `QUOTE_CONCURRENCY`, `DAILY_CACHE_MAX_ENTRIES`, `DERIVED_CACHE_MAX_ENTRIES`, `SEARCH_CACHE_TTL_SECONDS`, `BINANCE_BASE_URLS`, `LOG_LEVEL` | Scales to zero (`--min-instances=0`), max instances (`3` cert / `5` prod), `GZipMiddleware` before `CORSMiddleware`, zero upstream calls on curated chart requests, bounded LRU caches, streaming `256 KiB` body cap & `Cache-Control: no-store` on portfolios, blocks disallowed `EQUITY`/`CURRENCY` tickers | Serves `/api/v1/markets/catalog`, `/api/v1/markets/search`, `/api/v1/markets`, `/api/v1/markets/{symbol}/candles`, and `/api/v1/portfolio` |
| `fractanomics-back-sync-cert` / `fractanomics-back-sync-prod` | Google Cloud Run Job (`europe-west1`, `1Gi` RAM, same immutable image, `python -m app.sync`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT` (`roles/storage.objectUser` + `roles/run.invoker`); env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_HTTP_TIMEOUT_SECONDS`, `SYNC_CONCURRENCY` | `900s` task timeout, `2` retries, `Semaphore(6)` bounded concurrency + single retry, closed-bar enforcement, exchange-local calendar alignment, `12d` holiday gap tolerance, retroactive ETF split divergence full-backfill escalation, Core 5 + `20%` failure exit policy | Performs full `1D` backfill, self-healing gap/split recovery, and daily incremental merges across all 108 curated assets |
| `fractanomics-sync-cert-daily` / `fractanomics-sync-prod-daily` | Google Cloud Scheduler (`europe-west1`) | OAuth2 token generated as `SYNC_RUNNER_SERVICE_ACCOUNT` | Runs daily at `15 0 * * *` (`UTC`) against Cloud Run Jobs `:run` API | Triggers daily `1D` history refresh automatically |
| `fractanomics-market-data-<project>` | Google Cloud Storage (`europe-west1`) | IAM via GCE Metadata Server (`GcsTokenProvider` token cache; optional local `GCS_ACCESS_TOKEN` or `HISTORY_LOCAL_DIR` / `PORTFOLIO_LOCAL_DIR`) | Uniform bucket-level access + public-access-prevention; `14d` delete lifecycle on `pr-previews/` and `30d` delete lifecycle on `{cert,prod}/candles-ondemand/`; `ifGenerationMatch` optimistic concurrency for portfolios; isolated prefixes across `cert`, `prod`, and `pr-N` | Persists curated `1D` snapshots, TTL on-demand `1D` snapshots, and SHA-256 keyed workspace portfolio/watchlist JSON |
| Bounded In-Memory `TtlStaleCache` & `_DerivedCache` | Process memory inside Cloud Run container | None | Bounded `OrderedDict` LRU caches: quotes (`60s` TTL, `512` max), `1D` snapshots (`600s` TTL, `160` max, `24h` stale-on-error), derived `1W`–`3Y` (`320` max), search (`300s` TTL, `128` max), Binance pairs (`6h` TTL); **bypassed for portfolios** | Prevents container OOM across 108+ assets and enables sub-millisecond `1D`–`3Y` resampling |
| Yahoo Finance Chart & Search API | External public HTTP API (`query1.finance.yahoo.com`, `query2.finance.yahoo.com`, `fc.yahoo.com`) | None (keyless public endpoint) | `Semaphore(12)` quote concurrency + `query1` -> `query2` failover + `fc.yahoo.com` cookie/crumb retry on `401`/`429`; exchange-local timezone calendar alignment; search & metadata restricted strictly to `INDEX`, `ETF`, `FUTURE`, `CRYPTOCURRENCY` | Watchlist quotes, full daily history (`^GSPC`, `^IBEX`, `NG=F`, ETFs, etc.), and filtered asset discovery |
| Binance Public REST API | External public HTTP API (`api.binance.com`, `data-api.binance.vision`) | None (keyless public endpoint) | Automatic failover to `data-api.binance.vision` on HTTP != 200 (e.g. HTTP 451 geo-block); batch `/api/v3/ticker/24hr?symbols=[...]` quotes; cached `SPOT` `USDT` `exchangeInfo`; Yahoo `*-USD` failover | Crypto watchlist batch quotes, 35-day `1D` tail reconciliation, and on-demand crypto spot discovery |

### Functionality → System Call Matrix

| Functionality / User Flow | Entry Point | Target System | When Called / Trigger | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Service health & smoke probe | `health` / `api_health` ([`app/main.py`](../app/main.py)) | FastAPI process | `GET /health` or `GET /api/v1/health` (Cloud Run, CI smoke tests, Nginx probe) | Confirms container readiness and active environment (`local`, `cert`, `prod`) |
| Curated 108-asset catalog bootstrap | `get_markets_catalog` -> `MarketService.get_catalog` ([`app/services/market_service.py`](../app/services/market_service.py)) | In-memory `CORE_INSTRUMENTS` | `GET /api/v1/markets/catalog` on SPA mount | Returns all 108 curated symbols, groups, asset classes, native currencies, and default pins with zero upstream calls |
| Keyless multi-asset discovery | `search_markets` -> `MarketService.search_markets` ([`app/services/market_service.py`](../app/services/market_service.py)) | Curated catalog + `TtlStaleCache` -> Yahoo `/v1/finance/search` & Binance `exchangeInfo` | `GET /api/v1/markets/search?q=...` from Watchlist, Comparator, or Portfolio search | Returns relevance-ranked curated matches + filtered eligible non-curated Indices, ETFs, Futures, and Crypto pairs |
| Scoped or full watchlist quotes | `list_markets` -> `MarketService.get_markets_summary` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance batch `/ticker/24hr` & semaphore-bounded Yahoo Finance API | `GET /api/v1/markets?symbols=...` (initial load & 60s refresh) | Returns live price, change, `%` change, and native `currency` for scoped active symbols or full catalog |
| Full-history OHLCV chart series (`1D`–`3Y`) | `get_market_candles` -> `MarketService.get_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | Bounded LRU `TtlStaleCache` -> `GcsCandleStore` (curated or lazy on-demand) + `resample_daily_candles` | `GET /api/v1/markets/{symbol}/candles?interval=...` | Serves curated snapshots with zero upstream calls; lazily fetches, validates type, and caches non-curated tickers under `candles-ondemand/1D/` (with `403` memory fallback) |
| Workspace portfolio & synced watchlist load | `get_portfolio` -> `PortfolioService.get_portfolio` ([`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `GET /api/v1/portfolio` (`X-Portfolio-Key`) | Validates key entropy and returns stored intervals, `pinned_symbols`, and `custom_instruments` with `ETag` (`Cache-Control: no-store`) |
| Workspace conditional save | `put_portfolio` -> `PortfolioService.save_portfolio` ([`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `PUT /api/v1/portfolio` (`X-Portfolio-Key` + `If-Match`) | Enforces `256 KiB` cap, validates dynamic symbol syntax & non-overlapping intervals, and performs `ifGenerationMatch` CAS write |
| Daily 108-asset backfill & self-heal sync | `sync_all_instruments` ([`app/sync.py`](../app/sync.py)) | `YahooFinanceProvider` + `BinanceProvider` + `quality.py` -> `GcsCandleStore` (`schema_version=2`) | Cloud Scheduler (`00:15 UTC` daily), post-deploy workflow step, or `python -m app.sync` | Syncs 108 curated assets concurrently (`Semaphore(6)`), aligns exchange-local dates, escalates split/gap divergences, and persists gzipped snapshots |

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
    Preview["pr-preview.yml (--no-traffic --tag pr-N, 1Gi)"]
    Cleanup["pr-preview-cleanup.yml (--remove-tags pr-N)"]
    DeployCert["deploy-cert.yml (env: cert, 1Gi / 900s sync)"]
    PromoteProd["promote-prod.yml (env: prod, 1Gi / 900s sync)"]
  end

  subgraph GCP["Google Cloud Platform (europe-west1)"]
    WIF["Workload Identity Federation (github-actions / github-oidc)"]
    AR["Artifact Registry (fractanomics/fractanomics-back)"]
    GCS["GCS Bucket (fractanomics-market-data-*)"]
    RunCert["Cloud Run Service + Sync Job + Scheduler (cert)"]
    RunProd["Cloud Run Service + Sync Job + Scheduler (prod)"]
  end

  Bootstrap -->|"Provisions IAM/WIF, AR, GCS Bucket + 14d/30d Lifecycles, SAs & Vars"| WIF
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
  Preview -->|"Deploy pr-N (HISTORY=cert, ONDEMAND=pr-previews/pr-N, PORTFOLIO=pr-previews/pr-N)"| RunCert
  DeployCert -->|"Deploy service (1Gi), sync job (1Gi/900s), 00:15 UTC scheduler & backfill"| RunCert
  PromoteProd -->|"Promote service (1Gi), sync job (1Gi/900s), 00:15 UTC scheduler & backfill"| RunProd
  RunCert -->|"cert/candles/*, cert/candles-ondemand/*, cert/portfolios/*, pr-previews/*"| GCS
  RunProd -->|"prod/candles/*, prod/candles-ondemand/*, prod/portfolios/*"| GCS
```

### Automation & Pipeline Matrix

| Workflow / Script | Trigger / Schedule | External Systems Called | Purpose |
| :--- | :--- | :--- | :--- |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (`CI`) | `pull_request` (`main`), `push` (`main`), `workflow_dispatch` | GitHub Actions, PyPI (cached pip), local Docker build | Enforces `ruff`, `mypy`, `pytest`, bootstrap script syntax/dry-run, and Docker build |
| [`.github/workflows/pr-preview.yml`](../.github/workflows/pr-preview.yml) | `pull_request` (`opened`, `synchronize`, `reopened`, same-repo only) | GCP WIF, Artifact Registry, Cloud Run `fractanomics-back-cert` (`1Gi`, `cert` candles + isolated `pr-previews/pr-N` portfolios & on-demand), GitHub PR Comments API | Deploys zero-traffic `--tag pr-N` preview, verifies `/health`, `/api/v1/health`, and read-only `/api/v1/portfolio` `400`, and posts preview URL |
| [`.github/workflows/pr-preview-cleanup.yml`](../.github/workflows/pr-preview-cleanup.yml) | `pull_request` (`closed`, same-repo only) | GCP WIF, Cloud Run, GitHub PR Comments API | Removes `pr-N` Cloud Run traffic tag when the PR closes (objects under `pr-previews/` auto-expire after 14d via GCS lifecycle) |
| [`.github/workflows/deploy-cert.yml`](../.github/workflows/deploy-cert.yml) | `push` (`main`), `workflow_dispatch` (env: `cert`) | GCP WIF, Artifact Registry, Cloud Run Service & Job (`cert`, `1Gi` / `900s`), Cloud Scheduler (`15 0 * * *` UTC), GCS | Builds `@sha256` digest, deploys `fractanomics-back-cert` (`PORTFOLIO_GCS_PREFIX=cert`), verifies health & read-only portfolio route, updates `fractanomics-back-sync-cert`, and runs 108-asset backfill |
| [`.github/workflows/promote-prod.yml`](../.github/workflows/promote-prod.yml) | `workflow_dispatch` (env: `prod` manual approval) | GCP WIF, Artifact Registry, Cloud Run Service & Job (`prod`, `1Gi` / `900s`), Cloud Scheduler (`15 0 * * *` UTC), GCS | Promotes verified `cert` digest to `prod` (`PORTFOLIO_GCS_PREFIX=prod`) with zero rebuild, verifies health & read-only portfolio route, and executes sync |
| [`infra/bootstrap-gcp-github.sh`](../infra/bootstrap-gcp-github.sh) & [`infra/bootstrap-gcp-github.ps1`](../infra/bootstrap-gcp-github.ps1) | Manual operator run (`gcloud` + `gh`, zero `jq`) | GCP APIs (`run`, `artifactregistry`, `storage`, `cloudscheduler`, `iam`, `iamcredentials`, `cloudresourcemanager`), GitHub REST API (`environments`, `variables`, `rulesets`) | Idempotently bootstraps GCP + GitHub trunk infra, GCS bucket + `14d` `pr-previews/` & `30d` `candles-ondemand/` lifecycles, bucket-wide `objectViewer` + conditional portfolio & on-demand `objectUser` IAM for runtime SA, sync SA, and backend repo vars |
