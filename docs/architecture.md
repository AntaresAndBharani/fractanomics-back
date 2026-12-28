# Architecture & Infrastructure — `fractanomics-back`

> Canonical system, runtime, cloud infrastructure, and CI/CD delivery documentation for `fractanomics-back` (synchronized under Global Rule 4).

## Overview

`fractanomics-back` is a Python 3.12 + FastAPI market-data, asset-discovery, and workspace portfolio service for the Fractanomics trading terminal deployed on Google Cloud Run (`europe-west1`). It maintains canonical full-history daily (`1D`) OHLCV snapshots across **110 core instruments** (26 global indices incl. `IBEX35`, `CSI300`, `HSTECH`, and China indices; 25 commodity continuous futures incl. Natural Gas `NG=F`; 22 cryptocurrencies; 24 US/UCITS ETFs; and 13 crypto ETFs/ETPs) plus **1,538 deduplicated curated constituent stocks** across 12 headline indices (`US500`, `US100`, `US30`, `IBEX35`, `DAX40`, `FTSE100`, `HSI`, `HSCEI`, `HSTECH`, `CSI300`, `NIKKEI225`, `ASX200`) packaged in `app/data/constituents/*.json`. Core assets refresh daily via `fractanomics-back-sync-{cert,prod}` (`00:15 UTC`), while constituent stocks refresh via a dedicated **10-shard Cloud Run Job** (`fractanomics-back-sync-stocks-{cert,prod}`, `parallelism=4`, staggered `00:30` / `01:00 UTC`, triggered `--async` on deploy) with seamless lazy on-demand fallback for any not-yet-synced curated stock. Cross-device workspace portfolios & synced watchlists (`GET`/`PUT /api/v1/portfolio`) use GCS `ifGenerationMatch` optimistic concurrency over SHA-256 hashed `X-Portfolio-Key` capability tokens. Live search (`/api/v1/markets/search`) and lazy on-demand `1D` snapshots (`{prefix}/candles-ondemand/1D/`) expand discovery across eligible Yahoo Finance (`INDEX`, `ETF`, `FUTURE`, `CRYPTOCURRENCY`, `EQUITY`) & Binance instruments without API keys, and Yahoo `GBp`/`GBX` pence quotes/candles are normalized to `GBP` (÷ 100) without double-scaling.

## View 1 — Runtime & Cloud Infrastructure

```mermaid
flowchart LR
  subgraph Consumers["Callers & Edge Proxy"]
    FrontProxy["fractanomics-front (Nginx /api Reverse Proxy)"]
    DirectClient["Direct HTTPS Caller (/health, /docs, /api/v1/*)"]
    Scheduler["Cloud Scheduler (00:15 UTC Daily)"]
  end

  subgraph CloudRunApi["Cloud Run Service: fractanomics-back-cert / prod (1Gi)"]
    FastAPIApp["FastAPI App (app/main.py + SelectiveGZip + CORS + 256KiB Cap)"]
    MarketSvc["MarketService (catalog, scoped quotes, search, lazy on-demand)"]
    HorizonSvc["HorizonService (app/services/horizon_service.py, Norm200 + Brent XIRR NDJSON)"]
    RecentSvc["RecentEntriesService (app/services/recent_entries_service.py, Norm200 recent entries + pending signals NDJSON)"]
    PortfolioSvc["PortfolioService (app/services/portfolio_service.py, Key Hash + CAS)"]
    Cache["Bounded LRU TtlStaleCache & _DerivedCache (app/cache.py)"]
    Resampler["Calendar Resampler (app/providers/resample.py, 1D-3Y + Flag Union)"]
    TokenProv["GcsTokenProvider (app/storage/gcs_auth.py, Metadata OAuth)"]
    StoreCurated["GcsCandleStore / LocalFileCandleStore (candles/1D)"]
    StoreOnDemand["GcsCandleStore / LocalFileCandleStore (candles-ondemand/1D)"]
    StoreBundles["GcsBundleStore / LocalFileBundleStore (candles-ondemand/bundles/1D)"]
    StoreHorizons["GcsHorizonStore / LocalFileHorizonStore (candles-ondemand/horizons/1D)"]
    StoreRecent["GcsHorizonStore / LocalFileHorizonStore (candles-ondemand/recent-entries/1D)"]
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
    BundlePrefix["{ondemand_prefix}/candles-ondemand/bundles/1D/{scope}.json.gz (+ 30d TTL)"]
    HorizonPrefix["{ondemand_prefix}/candles-ondemand/horizons/1D/{sha256}.json.gz (+ 30d TTL)"]
    RecentPrefix["{ondemand_prefix}/candles-ondemand/recent-entries/1D/{sha256}.json.gz (+ 30d TTL)"]
    PortfolioPrefix["{portfolio_prefix}/portfolios/{sha256}.json (+ 14d pr-previews TTL)"]
  end

  subgraph Upstreams["External Keyless Market Data APIs"]
    YahooAPI["Yahoo Finance API (query1 -> query2 + fc.yahoo.com)"]
    BinanceAPI["Binance Public REST API (api.binance.com -> data-api.binance.vision)"]
  end

  FrontProxy -->|"HTTPS /api/* (GZip JSON, NDJSON /stream bypass, X-Portfolio-Key, If-Match, ETag)"| FastAPIApp
  DirectClient -->|"HTTPS (/catalog, /search, /markets, /candles, /candles/bundle, /strategies/buy-hold-horizons/stream, /strategies/recent-entries/stream, /portfolio)"| FastAPIApp
  FastAPIApp -->|"Catalog / Quotes / Search / Candles / Bundles"| MarketSvc
  FastAPIApp -->|"Unbuffered NDJSON stream (SelectiveGZip bypass)"| HorizonSvc
  FastAPIApp -->|"Uncached CAS read/write"| PortfolioSvc
  HorizonSvc -->|"Direct snapshot reads (bypasses _daily_cache)"| MarketSvc
  HorizonSvc -->|"Horizon LRU + gzipped payload cache"| StoreHorizons
  FastAPIApp -->|"Unbuffered NDJSON stream (SelectiveGZip bypass)"| RecentSvc
  RecentSvc -->|"Direct snapshot reads (bypasses _daily_cache)"| MarketSvc
  RecentSvc -->|"Recent-entries LRU + gzipped payload cache"| StoreRecent
  MarketSvc -->|"Quote 60s / Snapshot 10m / Search 5m / Binance Pairs 6h"| Cache
  MarketSvc -->|"Batch 24hr & SPOT exchangeInfo"| BinanceProv
  MarketSvc -->|"Semaphore-bounded quotes, search & on-demand 1D"| YahooProv
  MarketSvc -->|"Curated read-only 1D snapshot"| StoreCurated
  MarketSvc -->|"Lazy on-demand 1D read/best-effort write"| StoreOnDemand
  MarketSvc -->|"Pre-gzipped scope bundle read/write (single-flight, no RAM cache)"| StoreBundles
  MarketSvc -->|"In-memory UTC calendar buckets & flag propagation"| Resampler
  MarketSvc -.->|"Read-time flag fallback when schema_version < 2"| QualityMod
  PortfolioSvc -->|"Validate & CAS (ifGenerationMatch)"| PortfolioStore
  StoreCurated --> TokenProv
  StoreOnDemand --> TokenProv
  StoreBundles --> TokenProv
  StoreHorizons --> TokenProv
  StoreRecent --> TokenProv
  PortfolioStore --> TokenProv
  StoreCurated -->|"HTTPS GET /download alt=media"| CandlePrefix
  StoreOnDemand -->|"HTTPS GET/POST (in-memory fallback on 403)"| OnDemandPrefix
  StoreBundles -->|"HTTPS GET/POST raw .json.gz (application/octet-stream)"| BundlePrefix
  StoreHorizons -->|"HTTPS GET/POST raw .json.gz (application/octet-stream)"| HorizonPrefix
  StoreRecent -->|"HTTPS GET/POST raw .json.gz (application/octet-stream)"| RecentPrefix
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
| `fractanomics-back-cert` / `fractanomics-back-prod` | Google Cloud Run Service (`europe-west1`, `1Gi` RAM, `python:3.12-slim` non-root container) | Public `--allow-unauthenticated`; SA `BACK_RUNTIME_SERVICE_ACCOUNT` (`roles/storage.objectViewer` bucket-wide + conditional `roles/storage.objectUser` on `{cert,prod}/portfolios/`, `{cert,prod}/candles-ondemand/`, & `pr-previews/`); request capability header `X-Portfolio-Key` *(hashed SHA-256, never logged)*; env vars `APP_ENV`, `CORS_ORIGINS`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `HISTORY_LOCAL_DIR`, `ONDEMAND_GCS_PREFIX`, `ONDEMAND_HISTORY_TTL_SECONDS`, `ONDEMAND_HTTP_TIMEOUT_SECONDS`, `PORTFOLIO_GCS_BUCKET`, `PORTFOLIO_GCS_PREFIX`, `PORTFOLIO_LOCAL_DIR`, `PORTFOLIO_MAX_BYTES`, `QUOTE_TTL_SECONDS`, `QUOTE_CONCURRENCY`, `QUOTE_CACHE_MAX_ENTRIES`, `DAILY_CACHE_MAX_ENTRIES`, `DERIVED_CACHE_MAX_ENTRIES`, `SEARCH_CACHE_TTL_SECONDS`, `BUNDLE_BUILD_CONCURRENCY`, `BUNDLE_PART_SIZE`, `BUNDLE_SYNC_WINDOW_END_HOUR_UTC`, `BUNDLE_SYNC_WINDOW_TTL_SECONDS`, `BUNDLE_REFRESH_COOLDOWN_SECONDS`, `HORIZON_CONCURRENCY`, `HORIZON_CACHE_MAX_ENTRIES`, `RECENT_ENTRIES_CONCURRENCY`, `RECENT_ENTRIES_CACHE_MAX_ENTRIES`, `RECENT_ENTRIES_REFRESH_COOLDOWN_SECONDS`, `BINANCE_BASE_URLS`, `LOG_LEVEL` | Scales to zero (`--min-instances=0`), max instances (`3` cert / `5` prod), `_SelectiveGZipMiddleware` (bypasses `/stream` NDJSON endpoints) before `CORSMiddleware` (`GET`, `POST`, `PUT`, `OPTIONS`), unscoped `GET /api/v1/markets` stays scoped to 110 `CORE_INSTRUMENTS`, curated-stock on-demand fallback when `candles/1D/` is absent (non-stock curated assets strictly return 503 with zero upstream calls), blocks disallowed `CURRENCY`/`MUTUALFUND` tickers; bundle endpoint rounds Yahoo float32 noise, chunks large scopes (`BUNDLE_PART_SIZE=75` symbols/part), and streams raw pre-gzipped compact tuples safely under Cloud Run's HTTP/1.1 `32 MiB` / `1Gi` limits | Serves `/api/v1/markets/catalog` (optional `?group=` & `?index=`), `/api/v1/markets/search`, `/api/v1/markets`, `/api/v1/markets/{symbol}/candles`, `/api/v1/markets/candles/bundle`, `/api/v1/strategies/buy-hold-horizons/stream`, `/api/v1/strategies/recent-entries/stream`, and `/api/v1/portfolio` |
| `fractanomics-back-sync-cert` / `fractanomics-back-sync-prod` | Google Cloud Run Job (`europe-west1`, `1Gi` RAM, same immutable image, `python -m app.sync`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT` (`roles/storage.objectUser` + `roles/run.invoker`); env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_HTTP_TIMEOUT_SECONDS`, `SYNC_CONCURRENCY` | `900s` task timeout, `2` retries, `Semaphore(6)` bounded concurrency, closed-bar enforcement, exchange-local calendar alignment, `12d` holiday gap tolerance, split-divergence self-heal, Core 5 + `20%` failure exit policy | Performs full `1D` backfill and daily incremental merges across all 110 core instruments (incl. `CSI300`, `HSTECH`) |
| `fractanomics-back-sync-stocks-cert` / `fractanomics-back-sync-stocks-prod` | Google Cloud Run Job (`europe-west1`, `1Gi` RAM, `tasks=10`, `parallelism=4`, `python -m app.sync --scope stocks`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT` (`roles/storage.objectUser` + `roles/run.invoker`); env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_CONCURRENCY=2`, `SYNC_REQUEST_DELAY_SECONDS=0.25`, `SYNC_MAX_RETRIES=3` | `1800s` task timeout, modulo sharding via `CLOUD_RUN_TASK_INDEX`/`CLOUD_RUN_TASK_COUNT`, request pacing with jitter, exponential retry backoff, `20%` per-shard failure tolerance, non-blocking `--async` deploy trigger | Daily pre-sync of all 1,538 curated index constituent stocks into `{env}/candles/1D/` |
| `fractanomics-sync-{cert,prod}-daily` & `fractanomics-sync-stocks-{cert,prod}-daily` | Google Cloud Scheduler (`europe-west1`) | OAuth2 token generated as `SYNC_RUNNER_SERVICE_ACCOUNT` | Core: `15 0 * * *` UTC; Stocks cert: `30 0 * * *` UTC; Stocks prod: `0 1 * * *` UTC (staggered to avoid Yahoo bursts) | Triggers core and sharded stock `1D` history sync jobs automatically |
| `fractanomics-market-data-<project>` | Google Cloud Storage (`europe-west1`) | IAM via GCE Metadata Server (`GcsTokenProvider` token cache; optional local `GCS_ACCESS_TOKEN` or `HISTORY_LOCAL_DIR` / `PORTFOLIO_LOCAL_DIR`) | Uniform bucket-level access + public-access-prevention; `14d` delete lifecycle on `pr-previews/` and `30d` delete lifecycle on `{cert,prod}/candles-ondemand/`; `ifGenerationMatch` optimistic concurrency for portfolios; isolated prefixes across `cert`, `prod`, and `pr-N` | Persists curated `1D` snapshots (core + stocks), TTL on-demand `1D` snapshots, lazily built pre-gzipped market candle bundles (`candles-ondemand/bundles/1D/`), cached multi-horizon simulation results (`candles-ondemand/horizons/1D/`), cached recent-entries scan results (`candles-ondemand/recent-entries/1D/`), and SHA-256 keyed workspace portfolio/watchlist JSON |
| Bounded In-Memory `TtlStaleCache`, `_DerivedCache`, `HorizonService` & `RecentEntriesService` LRU | Process memory inside Cloud Run container | None | Bounded `OrderedDict` LRU caches: quotes (`60s` TTL, `2048` max), `1D` snapshots (`600s` TTL, `160` max, `24h` stale-on-error), derived `1W`–`3Y` (`320` max), search (`300s` TTL, `128` max), Binance pairs (`6h` TTL), horizon results (`128` max, `schema_version=2`, `02:00 UTC` cutoff); recent-entries results (`16` max, `schema_version=1`, `02:00 UTC` cutoff, `60s` refresh cooldown); **bypassed for portfolios, market candle bundles, and horizon / recent-entries snapshot reads** | Prevents container OOM across 1,600+ curated assets and enables sub-millisecond `1D`–`3Y` resampling and cached horizon and recent-entries responses |
| Yahoo Finance Chart & Search API | External public HTTP API (`query1.finance.yahoo.com`, `query2.finance.yahoo.com`, `fc.yahoo.com`) | None (keyless public endpoint) | `Semaphore(12)` quote concurrency + `query1` -> `query2` failover + `fc.yahoo.com` cookie/crumb retry on `401`/`429`; case-sensitive `GBp`/`GBX` -> `GBP` (÷ 100) normalization without double-scaling (`USX` & `CSPX.L` untouched); search & metadata restricted to `INDEX`, `ETF`, `FUTURE`, `CRYPTOCURRENCY`, `EQUITY`; `CSI300`/`HSTECH` use full-history Yahoo ETF proxies (`510300.SS`, `3033.HK`) since raw Yahoo index tickers return 1 bar | Watchlist quotes, full daily history (`^GSPC`, `^IBEX`, `510300.SS`, `3033.HK`, `NG=F`, ETFs, global equities), and filtered asset discovery |
| Binance Public REST API | External public HTTP API (`api.binance.com`, `data-api.binance.vision`) | None (keyless public endpoint) | Automatic failover to `data-api.binance.vision` on HTTP != 200 (e.g. HTTP 451 geo-block); batch `/api/v3/ticker/24hr?symbols=[...]` quotes; cached `SPOT` `USDT` `exchangeInfo`; Yahoo `*-USD` failover | Crypto watchlist batch quotes, 35-day `1D` tail reconciliation, and on-demand crypto spot discovery |

### Functionality → System Call Matrix

| Functionality / User Flow | Entry Point | Target System | When Called / Trigger | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Service health & smoke probe | `health` / `api_health` ([`app/main.py`](../app/main.py)) | FastAPI process | `GET /health` or `GET /api/v1/health` (Cloud Run, CI smoke tests, Nginx probe) | Confirms container readiness and active environment (`local`, `cert`, `prod`) |
| Curated catalog bootstrap | `get_markets_catalog` -> `MarketService.get_catalog` ([`app/services/market_service.py`](../app/services/market_service.py)) | In-memory `ALL_CURATED_INSTRUMENTS` (loaded from `app/data/constituents/*.json`) | `GET /api/v1/markets/catalog` (optional `?group=` & `?index=`) on SPA mount | Returns 110 core instruments + 1,538 constituent stocks with index membership, country, and `market_cap` metadata (zero upstream calls) |
| Keyless multi-asset discovery | `search_markets` -> `MarketService.search_markets` ([`app/services/market_service.py`](../app/services/market_service.py)) | Curated catalog + `TtlStaleCache` -> Yahoo `/v1/finance/search` & Binance `exchangeInfo` | `GET /api/v1/markets/search?q=...` from Watchlist, Comparator, or Portfolio search | Returns relevance-ranked curated matches (core + stocks) + filtered eligible non-curated Indices, Equities, ETFs, Futures, and Crypto pairs |
| Scoped or core watchlist quotes | `list_markets` -> `MarketService.get_markets_summary` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance batch `/ticker/24hr` & semaphore-bounded Yahoo Finance API | `GET /api/v1/markets?symbols=...` (initial load, page chunk, & 60s refresh) | Returns live price, change, `%` change, and normalized `currency` (`GBp`/`GBX` -> `GBP`) for scoped symbols (or 110 core when unscoped); scoped requests quote at most `1,000` unique valid symbols (extras dropped, warning logged) and cache-miss dynamic resolutions share a `QUOTE_CONCURRENCY`-sized semaphore |
| Full-history OHLCV chart series (`1D`–`3Y`) | `get_market_candles` -> `MarketService.get_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | Bounded LRU `TtlStaleCache` -> `GcsCandleStore` (curated or lazy on-demand) + `resample_daily_candles` | `GET /api/v1/markets/{symbol}/candles?interval=...` | Serves curated snapshots from GCS; curated stocks seamlessly fall back to on-demand (`known_spec`) if `candles/1D/` is absent; non-stock curated assets strictly return 503 |
| Curated market `1D` candle bundle | `get_market_candles_bundle` -> `MarketService.get_candles_bundle` ([`app/services/market_service.py`](../app/services/market_service.py)) | `GcsBundleStore` / `LocalFileBundleStore` (`candles-ondemand/bundles/1D/`) + `GcsCandleStore` (on rebuild only; zero upstream calls) | `GET /api/v1/markets/candles/bundle?scope=...` (optional `?part=0..99`, `?refresh=true`, `If-None-Match`) | Lazily builds and streams pre-gzipped rounded compact-tuple `1D` bundles per curated index/tab (chunked at `BUNDLE_PART_SIZE=75` symbols/part with per-part locks/keys so `US500` stays under `32 MiB` / `1Gi`), `02:00 UTC` cutoff (`30m` TTL during `00:00–01:59 UTC`), `60s` forced-refresh cooldown, degraded-build write skip (`<50%`), and `ETag`/`304` support |
| Multi-Horizon Buy & Hold Profit stream | `stream_buy_hold_horizons` -> `HorizonService.stream_horizons` ([`app/services/horizon_service.py`](../app/services/horizon_service.py), [`app/strategies/norm200.py`](../app/strategies/norm200.py)) | `GcsHorizonStore` / `LocalFileHorizonStore` (`candles-ondemand/horizons/1D/`, `schema_version=2`) + `MarketService.load_daily_snapshot_for_strategy` (bypasses `_daily_cache`; zero upstream calls) | `POST /api/v1/strategies/buy-hold-horizons/stream` (Stats view mount, universe exclusion/param change, or per-horizon `horizon_ids` Retry) | Streams unbuffered `application/x-ndjson` frames (`meta`, `progress`, `horizon`, `done`) for 7 Jan-1 horizons (`ytd`..`y20`) with strict pre-start warmup gate, pure-Python Norm200 ±1σ simulation emitting cumulative `Since YYYY` and single-pass standalone start-year (`Jan 1`–`Dec 31`) B&H metrics, date-bucketed Brent XIRR (`≥365d` gate), `Cache-Control: no-store`, and `X-Accel-Buffering: no` |
| Recent Strategy Entries scan (Entries view) | `stream_recent_entries` -> `RecentEntriesService.stream_recent_entries` ([`app/services/recent_entries_service.py`](../app/services/recent_entries_service.py), [`app/strategies/registry.py`](../app/strategies/registry.py), `extract_recent_entries_norm200` in [`app/strategies/norm200.py`](../app/strategies/norm200.py)) | `GcsHorizonStore` / `LocalFileHorizonStore` (`candles-ondemand/recent-entries/1D/`, `schema_version=1`) + `MarketService.load_daily_tail_for_strategy` / `GcsCandleStore.load_daily_tail` (off-loop `~220KB` tail-slice decoder + `FastCandle`; `httpx.Limits(max_connections=100, max_keepalive_connections=48)`; bypasses `_daily_cache`; zero upstream calls) | `POST /api/v1/strategies/recent-entries/stream` (Entries view mount / Refresh; optional `strategy_ids`, `extra_symbols`) | Scans all curated assets (core + index stocks) per implemented strategy, emitting unbuffered `application/x-ndjson` frames (`meta`, `progress`, `result`, `done` or `error`) with executed entries from the last 14 days and pending next-open signals (<= 5 days stale), pre-classified into `today` / `3d` / `1w` / `2w` windows; single-flight per cache key, persistent write skipped when < 50% of the universe loaded, `Cache-Control: no-store`, `X-Accel-Buffering: no` |
| Workspace portfolio & synced watchlist load | `get_portfolio` -> `PortfolioService.get_portfolio` ([`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `GET /api/v1/portfolio` (`X-Portfolio-Key`) | Validates key entropy and returns stored intervals, `pinned_symbols`, `custom_instruments` (incl. `stocks`/`equity`), and `watchlists` (incl. live `rules`) with `ETag` (`Cache-Control: no-store`) |
| Workspace conditional save | `put_portfolio` -> `PortfolioService.save_portfolio` ([`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `PUT /api/v1/portfolio` (`X-Portfolio-Key` + `If-Match`) | Enforces `256 KiB` cap, validates dynamic symbol syntax, non-overlapping intervals, and `watchlists` (max 20 lists × 1,000 symbols + max 20 `WatchlistIndexRule` entries with unique `index_id` per list, unique IDs/names, single default), and performs `ifGenerationMatch` CAS write |
| Daily core & sharded stock backfill sync | `sync_all_instruments` ([`app/sync.py`](../app/sync.py)) | `YahooFinanceProvider` + `BinanceProvider` + `quality.py` -> `GcsCandleStore` (`schema_version=2`) | Cloud Scheduler (`00:15` core / `00:30` & `01:00` stocks UTC), post-deploy workflow (`--async` for stocks), or `python -m app.sync --scope/--index` | Syncs 110 core assets or modulo-sharded 1,538 constituent stocks with pacing, exponential retry backoff, and split/gap self-heal |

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
    Claude["claude.yml (@claude mentions, Sonnet High + Opus Advisor)"]
    PRReview["pr-review.yml (Auto-fix, CI + Preview gate, squash-merge)"]
    SecReview["security-review.yml (Mon/Wed/Fri Opus Medium security audit & fix PR)"]
    DeployCert["deploy-cert.yml (env: cert, 1Gi / 900s sync)"]
    PromoteProd["promote-prod.yml (env: prod, 1Gi / 900s sync)"]
  end

  subgraph AI["Claude Code / Anthropic API"]
    Anthropic["anthropics/claude-code-action@v1 (CLAUDE_CODE_OAUTH_TOKEN)"]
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
  PR -->|"On PR open / sync / ready / reopen"| PRReview
  PR -->|"On PR close"| Cleanup
  Claude -->|"Interactive @claude responses"| Anthropic
  PRReview -->|"Sonnet High + Opus Advisor review & auto-fix"| Anthropic
  PRReview -->|"Polls CI + PR Preview; squash-merges (ORCHESTRATION_PAT)"| Merge
  SecReview -->|"Opus (latest) Medium security scan & fix"| Anthropic
  SecReview -->|"Opens/updates rolling PR (ORCHESTRATION_PAT)"| PR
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
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (`CI`) | `pull_request` (`main`), `push` (`main`), `workflow_dispatch` | GitHub Actions, PyPI (cached pip), local Docker build | Enforces `ruff`, `mypy`, `pytest`, bootstrap script syntax/dry-run, Docker build, and packaged constituent smoke check |
| [`.github/workflows/claude.yml`](../.github/workflows/claude.yml) (`Claude Code`) | `issue_comment`, `pull_request_review_comment`, `pull_request_review`, `issues` (when mentioning `@claude`) | Anthropic API via `anthropics/claude-code-action@v1` (`CLAUDE_CODE_OAUTH_TOKEN`), GitHub API | Runs interactive `@claude` assistant using floating Sonnet (High) + Opus Advisor; gracefully skips if token is unavailable |
| [`.github/workflows/pr-review.yml`](../.github/workflows/pr-review.yml) (`PR Review`) + [`.github/workflows/prompts/pr-review.md`](../.github/workflows/prompts/pr-review.md) | `pull_request` (`opened`, `synchronize`, `ready_for_review`, `reopened`, non-draft), `workflow_dispatch` | Anthropic API (`CLAUDE_CODE_OAUTH_TOKEN`), GitHub REST/PR API (`ORCHESTRATION_PAT` / `GITHUB_TOKEN`) | Automated Sonnet (High) + Opus Advisor PR review with in-place `[skip pr-review]` auto-fix, 3-round cap (`needs-human-review`), `review:approved` / `review:changes-requested` labels, zero-token `merge_only` fast-path, exact-SHA `CI` + `PR Preview` gating, and squash-merge |
| [`.github/workflows/security-review.yml`](../.github/workflows/security-review.yml) (`Security Review`) + [`.github/workflows/prompts/security-review.md`](../.github/workflows/prompts/security-review.md) + [`.github/workflows/scripts/security_review_publish.py`](../.github/workflows/scripts/security_review_publish.py) | `schedule` (`0 6 * * 1,3,5` UTC — Mon/Wed/Fri), `workflow_dispatch` (`dry_run`, `open_as_draft`) | Anthropic API (`CLAUDE_CODE_OAUTH_TOKEN`), PyPI (`pip-audit`), GitHub REST/PR/Issues API (`ORCHESTRATION_PAT` / `GITHUB_TOKEN`) | Automated floating Claude Opus (Medium) security audit & remediation; classifies findings as Critical/High/Medium/Low, writes `$GITHUB_STEP_SUMMARY`, pushes rolling branch `security/automated-audit` with remediation PR (or deduplicated tracking issue for manual-only findings); see [`docs/security-review-workflow.md`](security-review-workflow.md) |
| [`.github/workflows/pr-preview.yml`](../.github/workflows/pr-preview.yml) | `pull_request` (`opened`, `synchronize`, `reopened`, same-repo only) | GCP WIF, Artifact Registry, Cloud Run `fractanomics-back-cert` (`1Gi`, `cert` candles + isolated `pr-previews/pr-N` portfolios & on-demand), GitHub PR Comments API | Deploys zero-traffic `--tag pr-N` preview, verifies `/health`, `/api/v1/health`, and read-only `/api/v1/portfolio` `400`, and posts preview URL |
| [`.github/workflows/pr-preview-cleanup.yml`](../.github/workflows/pr-preview-cleanup.yml) | `pull_request` (`closed`, same-repo only) | GCP WIF, Cloud Run, GitHub PR Comments API | Removes `pr-N` Cloud Run traffic tag when the PR closes (objects under `pr-previews/` auto-expire after 14d via GCS lifecycle) |
| [`.github/workflows/deploy-cert.yml`](../.github/workflows/deploy-cert.yml) | `push` (`main`), `workflow_dispatch` (env: `cert`) | GCP WIF, Artifact Registry, Cloud Run Service & Jobs (`cert`: core `1Gi`/`900s` + stocks 10-task `1Gi`/`1800s`), Cloud Schedulers (`15 0 * * *` & `30 0 * * *` UTC), GCS | Builds `@sha256` digest, deploys `fractanomics-back-cert`, runs blocking 110-asset core backfill, deploys & triggers non-blocking `--async` sharded 1,538-stock sync |
| [`.github/workflows/promote-prod.yml`](../.github/workflows/promote-prod.yml) | `workflow_dispatch` (env: `prod` manual approval) | GCP WIF, Artifact Registry, Cloud Run Service & Jobs (`prod`: core `1Gi`/`900s` + stocks 10-task `1Gi`/`1800s`), Cloud Schedulers (`15 0 * * *` & `0 1 * * *` UTC), GCS | Promotes verified `cert` digest to `prod` with zero rebuild (optional `image_digest` input is passed via `env:` and must match `^sha256:[0-9a-f]{64}$`), runs blocking core sync, and deploys & triggers non-blocking `--async` sharded stock sync |
| [`infra/bootstrap-gcp-github.sh`](../infra/bootstrap-gcp-github.sh) & [`infra/bootstrap-gcp-github.ps1`](../infra/bootstrap-gcp-github.ps1) | Manual operator run (`gcloud` + `gh`, zero `jq`) | GCP APIs (`run`, `artifactregistry`, `storage`, `cloudscheduler`, `iam`, `iamcredentials`, `cloudresourcemanager`), GitHub REST API (`environments`, `variables`, `rulesets`) | Idempotently bootstraps GCP + GitHub trunk infra, GCS bucket + `14d` `pr-previews/` & `30d` `candles-ondemand/` lifecycles, bucket-wide `objectViewer` + conditional portfolio & on-demand `objectUser` IAM for runtime SA, sync SA, and backend repo vars |
| [`scripts/refresh_constituents.py`](../scripts/refresh_constituents.py) | Manual CLI (`--verify-yahoo`, `--enrich-market-cap-only`) | `yfiua.github.io`, Wikipedia, Global X HK, Yahoo Finance `/v8/finance/chart` & batch `/v7/finance/quote` (crumb flow) | Refreshes static `app/data/constituents/*.json` registries for all 12 indices and enriches constituents with `market_cap` for client-side Top N / % ranking |
