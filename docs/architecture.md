# Architecture & Infrastructure — `fractanomics-back`

> Canonical system, runtime, cloud infrastructure, and CI/CD delivery documentation for `fractanomics-back` (synchronized under Global Rule 4).

## Overview

`fractanomics-back` is a Python 3.12 + FastAPI market-data, asset-discovery, and authenticated workspace portfolio service for the Fractanomics trading terminal deployed on Google Cloud Run (`europe-west1`). All market, strategy, and portfolio endpoints require a valid session cookie (`__Host-fractanomics_session` in cert/prod) backed by Argon2id password hashes, SHA-256 hashed opaque session tokens, and persistent lockout state in a dedicated private GCS bucket (`AUTH_GCS_BUCKET`). Passwords are set and reset strictly via operator CLIs (`python -m app.cli.seed_user` and `python -m app.cli.set_password`) with zero external email or Secret Manager dependencies. It maintains canonical full-history daily (`1D`) OHLCV snapshots across **110 core instruments** plus **1,538 deduplicated curated constituent stocks** across 12 headline indices packaged in `app/data/constituents/*.json`. Core assets refresh daily via `fractanomics-back-sync-{cert,prod}` (`00:15 UTC`), while constituent stocks refresh via a dedicated **10-shard Cloud Run Job** (`fractanomics-back-sync-stocks-{cert,prod}`, `parallelism=4`, staggered `00:30` / `01:00 UTC`), followed by a dedicated **Recent Entries precompute job** (`fractanomics-back-entries-{cert,prod}`, `2 vCPU / 1Gi`, staggered `02:05` / `02:10 UTC`) that persists dated and `latest` snapshots for instant `GET /api/v1/strategies/recent-entries` retrieval. Account-owned workspace portfolios & synced watchlists (`GET`/`PUT /api/v1/portfolio`) use GCS `ifGenerationMatch` optimistic concurrency keyed by `sha256("account:" + user_id)` with one-time authenticated migration (`POST /api/v1/portfolio/import-legacy`).

## View 1 — Runtime & Cloud Infrastructure

```mermaid
flowchart LR
  subgraph Consumers["Callers & Edge Proxy"]
    FrontProxy["fractanomics-front (Nginx /api Reverse Proxy)"]
    DirectClient["Direct HTTPS Caller (/health, /api/v1/*)"]
    Scheduler["Cloud Scheduler (00:15 UTC Daily)"]
    SeedCLI["Operator CLIs (app.cli.seed_user, app.cli.set_password)"]
  end

  subgraph CloudRunApi["Cloud Run Service: fractanomics-back-cert / prod (1Gi)"]
    FastAPIApp["FastAPI App (app/main.py + SelectiveGZip + CORS + CSRF + 256KiB Cap)"]
    AuthSvc["AuthService (app/services/auth_service.py, Argon2id + CAS Lockout + CLI Password)"]
    AuthStore["GcsAuthStore / LocalFileAuthStore (auth/*)"]
    MarketSvc["MarketService (catalog, scoped quotes, search, lazy on-demand)"]
    HorizonSvc["HorizonService (app/services/horizon_service.py, Norm200, HA MA 1M & Weekly DCA + Brent XIRR NDJSON)"]
    RecentSvc["RecentEntriesService (app/services/recent_entries_service.py, Norm200 & HA MA 1M recent entries + signals NDJSON)"]
    PortfolioSvc["PortfolioService (app/services/portfolio_service.py, Account Key + CAS)"]
    IbkrSvc["IbkrService (app/services/ibkr_service.py, Flex v3 + XML Import + Cooldown)"]
    Cache["Bounded LRU TtlStaleCache & _DerivedCache (app/cache.py)"]
    Resampler["Calendar Resampler (app/providers/resample.py, 1D-3Y + Flag Union)"]
    TokenProv["GcsTokenProvider (app/storage/gcs_auth.py, Metadata OAuth)"]
    StoreCurated["GcsCandleStore / LocalFileCandleStore (candles/1D)"]
    StoreOnDemand["GcsCandleStore / LocalFileCandleStore (candles-ondemand/1D)"]
    StoreBundles["GcsBundleStore / LocalFileBundleStore (candles-ondemand/bundles/1D)"]
    StoreHorizons["GcsHorizonStore / LocalFileHorizonStore (candles-ondemand/horizons/1D)"]
    StoreRecent["GcsHorizonStore / LocalFileHorizonStore (candles-ondemand/recent-entries/1D)"]
    PortfolioStore["GcsPortfolioStore / LocalFilePortfolioStore (portfolios)"]
    IbkrStore["GcsIbkrStore / LocalFileIbkrStore (ibkr/*, Fernet Encrypted)"]
  end

  subgraph CloudRunJob["Cloud Run Job: fractanomics-back-sync-cert / prod (1Gi, 900s)"]
    SyncCLI["Daily Sync CLI (app/sync.py, Semaphore=6, Split Self-Heal)"]
    QualityMod["Quality & Continuity (app/providers/quality.py, 12d Holiday + Split Check)"]
    YahooProv["YahooFinanceProvider (Local TZ Align, Search, Crumb Retry)"]
    BinanceProv["BinanceProvider (api -> data-api.binance.vision, Batch 24hr + exchangeInfo)"]
    StoreWrite["GcsCandleStore (Atomic Gzipped JSON Write)"]
  end

  subgraph EntriesJob["Cloud Run Job: fractanomics-back-entries-cert / prod (2vCPU, 1Gi, 600s)"]
    EntriesCLI["Precompute Entries CLI (app/precompute_entries.py, Concurrency=48)"]
  end

  subgraph AuthStorage["Private Auth Bucket (fractanomics-auth-*)"]
    AuthObjects["{env}/auth/ (users, hashed indexes, sessions)"]
    IbkrObjects["{env}/ibkr/ (encrypted Flex tokens + gzipped snapshots)"]
  end

  subgraph GCPStorage["Google Cloud Storage (europe-west1)"]
    CandlePrefix["{env}/candles/1D/{SYMBOL}.json.gz"]
    OnDemandPrefix["{ondemand_prefix}/candles-ondemand/1D/{SYMBOL}.json.gz (+ 30d TTL)"]
    BundlePrefix["{ondemand_prefix}/candles-ondemand/bundles/1D/{scope}.json.gz (+ 30d TTL)"]
    HorizonPrefix["{ondemand_prefix}/candles-ondemand/horizons/1D/{sha256}.json.gz (+ 30d TTL)"]
    RecentPrefix["{ondemand_prefix}/candles-ondemand/recent-entries/1D/{sha256}.json.gz (dated + latest, + 30d TTL)"]
    PortfolioPrefix["{portfolio_prefix}/portfolios/{sha256}.json (+ 14d pr-previews TTL)"]
  end

  subgraph External["External APIs"]
    YahooAPI["Yahoo Finance API (query1 -> query2 + fc.yahoo.com)"]
    BinanceAPI["Binance Public REST API (api.binance.com -> data-api.binance.vision)"]
    IbkrFlexAPI["IBKR Flex Web Service v3 (ndcdyn.interactivebrokers.com)"]
  end

  FrontProxy -->|"HTTPS /api/* (HttpOnly session cookie, GZip JSON, NDJSON /stream bypass, If-Match, ETag)"| FastAPIApp
  DirectClient -->|"HTTPS (/health, /api/v1/health, /api/v1/auth/*)"| FastAPIApp
  FastAPIApp -->|"Session auth, login, lockout, change-password"| AuthSvc
  AuthSvc -->|"CAS reads/writes (ifGenerationMatch)"| AuthStore
  SeedCLI -->|"Seed user / set password (Argon2id, revoke sessions)"| AuthSvc
  AuthStore --> TokenProv
  AuthStore -->|"HTTPS GET/POST/DELETE (runtime SA only)"| AuthObjects
  FastAPIApp -->|"Authenticated IBKR connection, Flex sync & XML import"| IbkrSvc
  IbkrSvc -->|"Encrypted token + gzipped snapshot"| IbkrStore
  IbkrSvc -->|"SendRequest / GetStatement v3 (1019 retry; bounded transient HTTP 403/429/5xx retry)"| IbkrFlexAPI
  IbkrSvc -->|"Fallback ISIN/ticker resolution"| YahooProv
  IbkrStore --> TokenProv
  IbkrStore -->|"HTTPS GET/POST/DELETE (runtime SA only)"| IbkrObjects
  FastAPIApp -->|"Authenticated Catalog / Quotes / Search / Candles / Bundles"| MarketSvc
  FastAPIApp -->|"Authenticated unbuffered NDJSON stream"| HorizonSvc
  FastAPIApp -->|"Authenticated account-owned CAS read/write & legacy import"| PortfolioSvc
  HorizonSvc -->|"Direct snapshot reads (bypasses _daily_cache)"| MarketSvc
  HorizonSvc -->|"Horizon LRU + gzipped payload cache"| StoreHorizons
  FastAPIApp -->|"Authenticated GET snapshot (ETag/304) + fallback NDJSON stream"| RecentSvc
  RecentSvc -->|"Direct snapshot reads (bypasses _daily_cache)"| MarketSvc
  RecentSvc -->|"Recent-entries LRU + gzipped payload cache (dated + latest)"| StoreRecent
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
  Scheduler -->|"OIDC/OAuth POST :run (02:05 / 02:10 UTC)"| EntriesCLI
  EntriesCLI -->|"Tail-slice read of curated 1D snapshots"| CandlePrefix
  EntriesCLI -->|"Write dated + latest .json.gz (roles/storage.objectUser)"| RecentPrefix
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
| `fractanomics-back-cert` / `fractanomics-back-prod` | Google Cloud Run Service (`europe-west1`, `1Gi` RAM, `python:3.12-slim` non-root container) | Cloud Run `--allow-unauthenticated` (app-level `require_authenticated_user` enforces HttpOnly cookie session on all market/strategy/portfolio/IBKR routes); SA `BACK_RUNTIME_SERVICE_ACCOUNT`; env vars `APP_ENV`, `CORS_ORIGINS`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `HISTORY_LOCAL_DIR`, `ONDEMAND_GCS_PREFIX`, `ONDEMAND_HISTORY_TTL_SECONDS`, `ONDEMAND_HTTP_TIMEOUT_SECONDS`, `PORTFOLIO_GCS_BUCKET`, `PORTFOLIO_GCS_PREFIX`, `PORTFOLIO_LOCAL_DIR`, `PORTFOLIO_MAX_BYTES`, `AUTH_GCS_BUCKET`, `AUTH_GCS_PREFIX`, `AUTH_LOCAL_DIR`, `AUTH_SESSION_TTL_SECONDS`, `AUTH_REMEMBER_TTL_SECONDS`, `AUTH_MAX_FAILED_ATTEMPTS`, `AUTH_LOCKOUT_SECONDS`, `IBKR_GCS_BUCKET`, `IBKR_GCS_PREFIX`, `IBKR_LOCAL_DIR`, `IBKR_FLEX_BASE_URL`, `IBKR_MAX_UPLOAD_BYTES`, `IBKR_SYNC_COOLDOWN_SECONDS`, `IBKR_HTTP_TIMEOUT_SECONDS`, `APP_PUBLIC_BASE_URL`, `QUOTE_TTL_SECONDS`, `QUOTE_CONCURRENCY`, `QUOTE_CACHE_MAX_ENTRIES`, `DAILY_CACHE_MAX_ENTRIES`, `DERIVED_CACHE_MAX_ENTRIES`, `SEARCH_CACHE_TTL_SECONDS`, `BUNDLE_BUILD_CONCURRENCY`, `BUNDLE_PART_SIZE`, `BUNDLE_SYNC_WINDOW_END_HOUR_UTC`, `BUNDLE_SYNC_WINDOW_TTL_SECONDS`, `BUNDLE_REFRESH_COOLDOWN_SECONDS`, `HORIZON_CONCURRENCY`, `HORIZON_CACHE_MAX_ENTRIES`, `RECENT_ENTRIES_CONCURRENCY`, `RECENT_ENTRIES_CACHE_MAX_ENTRIES`, `RECENT_ENTRIES_REFRESH_COOLDOWN_SECONDS`, `RECENT_ENTRIES_LATEST_RAM_TTL_SECONDS`, `RECENT_ENTRIES_MAX_SNAPSHOT_AGE_DAYS`, `BINANCE_BASE_URLS`, `LOG_LEVEL`; optional Secret Manager secret `IBKR_ENCRYPTION_KEY` (bound via `IBKR_ENCRYPTION_KEY_SECRET` repo var) | Scales to zero (`--min-instances=0`), max instances (`3` cert / `5` prod); CSRF `Origin`/`Referer` checks on state-changing routes; `private, max-age=300` on bundles & recent-entries snapshots, `no-store` on all auth/portfolio/IBKR responses; `_SelectiveGZipMiddleware` (bypasses `/stream`) before `CORSMiddleware` (`GET`, `POST`, `PUT`, `DELETE`, `OPTIONS`) | Serves public `/health`, `/api/v1/health`, `/api/v1/auth/{login,logout}`, and authenticated `/api/v1/auth/{me,logout-all,change-password}`, market, strategy snapshot/stream, portfolio, and IBKR APIs |
| `fractanomics-auth-<project>` | Google Cloud Storage (`europe-west1`) | IAM strictly restricted to `BACK_RUNTIME_SERVICE_ACCOUNT` (`roles/storage.objectUser`); zero access for `SYNC_RUNNER_SERVICE_ACCOUNT` | Uniform bucket-level access + public-access-prevention; never shared with `HISTORY_GCS_BUCKET`; stores Argon2id hashes, SHA-256 lookup indexes, hashed opaque sessions (`{env}/auth/*`), Fernet-encrypted IBKR Flex tokens, and gzipped IBKR snapshots (`{env}/ibkr/*`) | Persistent auth identity, lockout counters, sessions, and private IBKR account data surviving scale-to-zero |
| `fractanomics-back-sync-cert` / `fractanomics-back-sync-prod` | Google Cloud Run Job (`europe-west1`, `1Gi` RAM, same immutable image, `python -m app.sync`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT` (`roles/storage.objectUser` on market-data bucket only + `roles/run.invoker`); env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_HTTP_TIMEOUT_SECONDS`, `SYNC_CONCURRENCY` | `900s` task timeout, `2` retries, `Semaphore(6)` bounded concurrency, closed-bar enforcement, exchange-local calendar alignment, `12d` holiday gap tolerance, split-divergence self-heal, Core 5 + `20%` failure exit policy | Performs full `1D` backfill and daily incremental merges across all 110 core instruments |
| `fractanomics-back-sync-stocks-cert` / `fractanomics-back-sync-stocks-prod` | Google Cloud Run Job (`europe-west1`, `1Gi` RAM, `tasks=10`, `parallelism=4`, `python -m app.sync --scope stocks`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT`; env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_CONCURRENCY=2`, `SYNC_REQUEST_DELAY_SECONDS=0.25`, `SYNC_MAX_RETRIES=3` | `1800s` task timeout, modulo sharding, request pacing with jitter, exponential retry backoff, `20%` per-shard failure tolerance | Daily pre-sync of all 1,538 curated index constituent stocks into `{env}/candles/1D/` |
| `fractanomics-back-entries-cert` / `fractanomics-back-entries-prod` | Google Cloud Run Job (`europe-west1`, `2 vCPU`, `1Gi` RAM, same immutable image, `python -m app.precompute_entries`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT`; env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `RECENT_ENTRIES_CONCURRENCY=48` | `600s` task timeout, `2` retries, 50% minimum valid-asset coverage guard before persisting | Precomputes dated and `latest` curated Recent Entries snapshots for instant web retrieval |
| `fractanomics-sync-{cert,prod}-daily`, `fractanomics-sync-stocks-{cert,prod}-daily` & `fractanomics-entries-{cert,prod}-daily` | Google Cloud Scheduler (`europe-west1`) | OAuth2 token generated as `SYNC_RUNNER_SERVICE_ACCOUNT` | Core: `15 0 * * *` UTC; Stocks cert/prod: `30 0 * * *` / `0 1 * * *` UTC; Entries cert/prod: `5 2 * * *` / `10 2 * * *` UTC | Triggers core sync, sharded stock sync, and daily recent-entries precompute jobs automatically |
| `fractanomics-market-data-<project>` | Google Cloud Storage (`europe-west1`) | IAM via GCE Metadata Server (`GcsTokenProvider`; optional local `GCS_ACCESS_TOKEN` or `HISTORY_LOCAL_DIR` / `PORTFOLIO_LOCAL_DIR`) | Uniform bucket-level access + public-access-prevention; `14d` `pr-previews/` & `30d` `candles-ondemand/` delete lifecycles; `ifGenerationMatch` CAS for portfolios | Persists curated `1D` snapshots, on-demand snapshots, bundles, horizon caches, recent-entries caches (dated + `latest`), and account-keyed portfolio JSON |
| Bounded In-Memory `TtlStaleCache`, `_DerivedCache`, `HorizonService`, `RecentEntriesService` LRU & `InMemoryRateLimiter` | Process memory inside Cloud Run container | None | Bounded `OrderedDict` LRU caches (incl. 5m `latest` TTL & 10m `extra_symbols` TTL) + bounded sliding-window IP/cooldown limiter (`max_keys=2048`) | Prevents OOM, enables fast resampling, and blunts burst auth/IBKR abuse before GCS |
| Yahoo Finance Chart & Search API | External public HTTP API (`query1.finance.yahoo.com`, `query2.finance.yahoo.com`, `fc.yahoo.com`) | None (keyless public endpoint) | `Semaphore(12)` quote concurrency + failover + crumb retry; `GBp`/`GBX` -> `GBP` normalization | Watchlist quotes, full daily history, filtered asset discovery, and IBKR ISIN/ticker fallback lookup |
| Binance Public REST API | External public HTTP API (`api.binance.com`, `data-api.binance.vision`) | None (keyless public endpoint) | Automatic mirror failover on HTTP != 200; batch `/ticker/24hr` quotes; cached `SPOT` `USDT` `exchangeInfo` | Crypto watchlist batch quotes, 35-day `1D` tail reconciliation, and discovery |
| IBKR Flex Web Service v3 | External HTTPS API (`ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService`) | Per-user read-only Flex Token (`IBKR_ENCRYPTION_KEY` Fernet-encrypted at rest; never logged or returned) | `v=3`, ignores legacy `<Url>` tag, bounded `1019` retry polling, bounded (max 2 retries) transient HTTP `403`/`429`/`5xx` retry with Flex-compatible headers and token-free HTTP error logging, `defusedxml` XXE-safe parser, `60s` per-user sync cooldown | Read-only retrieval of positions, trades, cash balances, cash flows, and NAV equity history |

### Functionality → System Call Matrix

| Functionality / User Flow | Entry Point | Target System | When Called / Trigger | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Service health & smoke probe | `health` / `api_health` ([`app/main.py`](../app/main.py)) | FastAPI process | `GET /health` or `GET /api/v1/health` (Cloud Run, CI smoke tests, Nginx probe) | Confirms container readiness and active environment (`local`, `cert`, `prod`) |
| Session login & remember-me | `auth_login` -> `AuthService.authenticate` ([`app/services/auth_service.py`](../app/services/auth_service.py)) | `GcsAuthStore` / `LocalFileAuthStore` + `InMemoryRateLimiter` | `POST /api/v1/auth/login` | Verifies Argon2id hash (dummy verify on missing user), enforces persistent 5-attempt/15-min lockout, issues HttpOnly session cookie (`24h` or `30d`), `Cache-Control: no-store` |
| Session check / logout / logout-all | `auth_me` / `auth_logout` / `auth_logout_all` ([`app/main.py`](../app/main.py)) | `GcsAuthStore` / `LocalFileAuthStore` | `GET /api/v1/auth/me`, `POST /api/v1/auth/logout`, `POST /api/v1/auth/logout-all` | Validates active session cookie (`session_version` match), deletes single session, or increments `session_version` to revoke every device |
| Authenticated password change | `auth_change_password` ([`app/services/auth_service.py`](../app/services/auth_service.py)) | `GcsAuthStore` / `LocalFileAuthStore` | `POST /api/v1/auth/change-password` | Applies per-IP rate limit (`429 RATE_LIMITED`), verifies current password, enforces strength policy, increments `session_version`, and rotates cookie so only current device stays signed in |
| Operator user seed & CLI password reset | `main` ([`app/cli/seed_user.py`](../app/cli/seed_user.py), [`app/cli/set_password.py`](../app/cli/set_password.py)) | `GcsAuthStore` / `LocalFileAuthStore` | Manual operator run (`python -m app.cli.seed_user` / `python -m app.cli.set_password`) | Creates accounts with masked interactive/stdin Argon2id password or resets passwords (unlocking account and revoking all sessions; no email service) |
| Curated catalog bootstrap | `get_markets_catalog` -> `MarketService.get_catalog` ([`app/services/market_service.py`](../app/services/market_service.py)) | In-memory `ALL_CURATED_INSTRUMENTS` | `GET /api/v1/markets/catalog` (auth required) | Returns 110 core instruments + 1,538 constituent stocks with metadata |
| Keyless multi-asset discovery | `search_markets` -> `MarketService.search_markets` ([`app/services/market_service.py`](../app/services/market_service.py)) | Curated catalog + `TtlStaleCache` -> Yahoo & Binance | `GET /api/v1/markets/search?q=...` (auth required) | Relevance-ranked curated and eligible non-curated search |
| Scoped or core watchlist quotes | `list_markets` -> `MarketService.get_markets_summary` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance & Yahoo Finance | `GET /api/v1/markets?symbols=...` (auth required) | Live prices & normalized currencies for scoped or core symbols |
| Full-history OHLCV chart series (`1D`–`3Y`) | `get_market_candles` -> `MarketService.get_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> `GcsCandleStore` + `resample_daily_candles` | `GET /api/v1/markets/{symbol}/candles?interval=...` (auth required) | Serves curated or lazy on-demand resampled OHLCV bars |
| Curated market `1D` candle bundle | `get_market_candles_bundle` -> `MarketService.get_candles_bundle` ([`app/services/market_service.py`](../app/services/market_service.py)) | `GcsBundleStore` + `GcsCandleStore` | `GET /api/v1/markets/candles/bundle?scope=...` (auth required; `Cache-Control: private, max-age=300`) | Pre-gzipped compact-tuple `1D` bundles chunked at 75 symbols/part |
| Multi-Horizon Buy & Hold Profit stream | `stream_buy_hold_horizons` -> `HorizonService.stream_horizons` ([`app/services/horizon_service.py`](../app/services/horizon_service.py)) | `GcsHorizonStore` + `MarketService.load_daily_snapshot_for_strategy` | `POST /api/v1/strategies/buy-hold-horizons/stream` (auth required) | Unbuffered NDJSON stream of 7 Jan-1 horizons across `norm200_1s`, `ha_ma_1m`, and `dca_weekly` |
| Recent Strategy Entries snapshot read | `get_recent_entries` -> `RecentEntriesService.get_snapshot` ([`app/services/recent_entries_service.py`](../app/services/recent_entries_service.py)) | `GcsHorizonStore` (`latest` / dated key) + cached `extra_symbols` | `GET /api/v1/strategies/recent-entries` (auth required; `ETag` / `304`) | Instant GZip retrieval of precomputed curated snapshot (`404 RECENT_ENTRIES_SNAPSHOT_MISSING` when absent) |
| Recent Strategy Entries live fallback scan | `stream_recent_entries` -> `RecentEntriesService.stream_recent_entries` ([`app/services/recent_entries_service.py`](../app/services/recent_entries_service.py)) | `GcsHorizonStore` + `GcsCandleStore.load_daily_tail` (tail slice for `norm200_1s`; full fast decode `max_tail_bytes=0` when `ha_ma_1m` is scanned) | `POST /api/v1/strategies/recent-entries/stream` (auth required) | Unbuffered NDJSON fallback scan that warms both dated & `latest` caches |
| Daily Recent Entries precompute batch | `precompute_entries` -> `RecentEntriesService.precompute_curated_entries` ([`app/precompute_entries.py`](../app/precompute_entries.py)) | `GcsCandleStore` -> `GcsHorizonStore` | Cloud Scheduler (`02:05` / `02:10 UTC`), post-deploy workflow, manual CLI | Scans full curated universe off the web path and persists dated + `latest` snapshots |
| Account-owned portfolio load & save | `get_portfolio` / `put_portfolio` -> `PortfolioService` ([`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `GET`/`PUT /api/v1/portfolio` (auth required; `key_hash = sha256("account:" + user_id)`) | Loads/saves account portfolio & watchlists with `ifGenerationMatch` CAS, `256 KiB` cap, and `Cache-Control: no-store` |
| One-time legacy portfolio import | `import_legacy_portfolio` ([`app/main.py`](../app/main.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `POST /api/v1/portfolio/import-legacy` (auth required + legacy `X-Portfolio-Key`) | Copies legacy pairing-key portfolio into authenticated account strictly once when account has no saved portfolio (`409` if already populated) |
| IBKR Flex connection management | `get_ibkr_status` / `upsert_ibkr_connection` / `delete_ibkr_connection` -> `IbkrService` ([`app/services/ibkr_service.py`](../app/services/ibkr_service.py)) | `GcsIbkrStore` (`AUTH_GCS_BUCKET`) + `IbkrCrypto` | `GET`/`PUT`/`DELETE /api/v1/ibkr/{status,connection}` (auth + CSRF + `no-store`) | Manages Fernet-encrypted Flex Token & Query ID (fail-closed `503` if `IBKR_ENCRYPTION_KEY` unset) and returns safe masked hints |
| IBKR Flex sync & XML import | `sync_ibkr_account` / `import_ibkr_xml` / `get_ibkr_snapshot` -> `IbkrService` ([`app/services/ibkr_service.py`](../app/services/ibkr_service.py)) | `IbkrFlexClient` (`ndcdyn.interactivebrokers.com`), `YahooFinanceProvider`, `GcsIbkrStore` | `GET /api/v1/ibkr/snapshot`, `POST /api/v1/ibkr/{sync,import-xml}` (auth + CSRF + cooldown / `10 MiB` cap) | Fetches/parses Activity Flex XML (`defusedxml`), resolves symbols to portal tickers (curated catalog locally first; Yahoo fallback limited to 200 unresolved symbols per snapshot build), and persists gzipped snapshots in `AUTH_GCS_BUCKET` |
| Daily core & sharded stock backfill sync | `sync_all_instruments` ([`app/sync.py`](../app/sync.py)) | `YahooFinanceProvider` + `BinanceProvider` + `quality.py` -> `GcsCandleStore` | Cloud Scheduler / post-deploy workflow / manual CLI | Syncs 110 core assets or modulo-sharded 1,538 constituent stocks |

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
    Preview["pr-preview.yml (--no-traffic --tag pr-N, front-origin auto-discovery, 401 auth-gate smoke)"]
    Cleanup["pr-preview-cleanup.yml (--remove-tags pr-N)"]
    Claude["claude.yml (@claude mentions, Sonnet High + Opus Advisor)"]
    PRReview["pr-review.yml (Auto-fix, CI + Preview gate, squash-merge)"]
    SecReview["security-review.yml (Mon/Wed/Fri Opus Medium security audit & fix PR)"]
    UpdatePlugins["update-claude-plugins.yml (Sunday 05:00 UTC, vendored plugin sync PR)"]
    DeployCert["deploy-cert.yml (env: cert, AUTH_GCS_BUCKET, front-origin auto-discovery, 401 + CSRF smoke)"]
    PromoteProd["promote-prod.yml (env: prod, AUTH_GCS_BUCKET, front-origin auto-discovery, 401 + CSRF smoke)"]
  end

  subgraph AI["Claude Code / Anthropic API"]
    Anthropic["anthropics/claude-code-action@v1 (CLAUDE_CODE_OAUTH_TOKEN)"]
    Plugins[".claude/plugins (vendored anthropics/claude-plugins-official subset, checksum-pinned)"]
    Upstream["anthropics/claude-plugins-official (GitHub tarball)"]
  end

  subgraph GCP["Google Cloud Platform (europe-west1)"]
    WIF["Workload Identity Federation (github-actions / github-oidc)"]
    AR["Artifact Registry (fractanomics/fractanomics-back)"]
    GCS["GCS Market Bucket (fractanomics-market-data-*)"]
    AuthGCS["Private Auth Bucket (fractanomics-auth-*)"]
    RunCert["Cloud Run Service + Sync Job + Scheduler (cert)"]
    RunProd["Cloud Run Service + Sync Job + Scheduler (prod)"]
  end

  Bootstrap -->|"Provisions IAM/WIF, AR, Market & Auth Buckets, SAs & Vars"| WIF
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
  UpdatePlugins -->|"Downloads pinned upstream SHA, validates checksums"| Upstream
  UpdatePlugins -->|"Opens/updates rolling PR chore/update-claude-plugins (ORCHESTRATION_PAT)"| PR
  Plugins -.->|"plugin_marketplaces: ./.claude/plugins"| Anthropic
  Merge -->|"Immutable @sha256 digest"| DeployCert
  ManualProd -->|"Zero-rebuild digest promotion"| PromoteProd
  Preview -->|"OIDC token exchange"| WIF
  DeployCert -->|"OIDC token exchange"| WIF
  PromoteProd -->|"OIDC token exchange"| WIF
  WIF -->|"Push/verify image"| AR
  Preview -->|"Deploy pr-N (--clear-secrets, 401 smoke check)"| RunCert
  DeployCert -->|"Deploy service (--clear-secrets, latestCreatedRevisionName) + sync jobs"| RunCert
  PromoteProd -->|"Promote service (--clear-secrets, latestCreatedRevisionName) + sync jobs"| RunProd
  RunCert -->|"cert/candles/*, cert/candles-ondemand/*, cert/portfolios/*, pr-previews/*"| GCS
  RunProd -->|"prod/candles/*, prod/candles-ondemand/*, prod/portfolios/*"| GCS
  RunCert -->|"cert/auth/*, cert/ibkr/*, pr-previews/*/auth/*, pr-previews/*/ibkr/*"| AuthGCS
  RunProd -->|"prod/auth/*, prod/ibkr/*"| AuthGCS
```

### Automation & Pipeline Matrix

| Workflow / Script | Trigger / Schedule | External Systems Called | Purpose |
| :--- | :--- | :--- | :--- |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (`CI`) | `pull_request` (`main`), `push` (`main`), `workflow_dispatch` | GitHub Actions, PyPI (cached pip), local Docker build | Enforces `ruff`, `mypy`, `pytest`, bootstrap script syntax/dry-run, Docker build, and packaged constituent smoke check |
| [`.github/workflows/claude.yml`](../.github/workflows/claude.yml) (`Claude Code`) | `issue_comment`, `pull_request_review_comment`, `pull_request_review`, `issues` (when mentioning `@claude`) | Anthropic API via `anthropics/claude-code-action@v1` (`CLAUDE_CODE_OAUTH_TOKEN`), GitHub API | Runs interactive `@claude` assistant with the vendored `.claude/plugins` marketplace (`code-review`, `pr-review-toolkit`, `security-guidance`, `code-simplifier`, `claude-md-management`, `feature-dev`, `commit-commands`) |
| [`.github/workflows/pr-review.yml`](../.github/workflows/pr-review.yml) (`PR Review`) + [`.github/workflows/prompts/pr-review.md`](../.github/workflows/prompts/pr-review.md) | `pull_request` (`opened`, `synchronize`, `ready_for_review`, `reopened`, non-draft), `workflow_dispatch` | Anthropic API (`CLAUDE_CODE_OAUTH_TOKEN`), GitHub REST/PR API (`ORCHESTRATION_PAT` / `GITHUB_TOKEN`) | Automated PR review with `[skip pr-review]` auto-fix, CI + Preview gating, and squash-merge; loads vendored review plugins (`code-review`, `pr-review-toolkit`, `security-guidance`, `code-simplifier`, `claude-md-management`) |
| [`.github/workflows/security-review.yml`](../.github/workflows/security-review.yml) (`Security Review`) | `schedule` (`0 6 * * 1,3,5` UTC), `workflow_dispatch` | Anthropic API (`CLAUDE_CODE_OAUTH_TOKEN`), PyPI (`pip-audit`), GitHub API | Automated security audit & remediation PRs; loads vendored `security-guidance` (pattern rules only) |
| [`.github/workflows/update-claude-plugins.yml`](../.github/workflows/update-claude-plugins.yml) (`Update Claude Plugins`) + [`sync_claude_plugins.py`](../.github/workflows/scripts/sync_claude_plugins.py) | `schedule` (`0 5 * * 0` UTC), `workflow_dispatch` (`dry_run`, `target_ref`) | GitHub API/tarball of `anthropics/claude-plugins-official`, GitHub PR API (`ORCHESTRATION_PAT` / `GITHUB_TOKEN`) | Refreshes the vendored `.claude/plugins/` marketplace, verifies SHA-256 manifest, and opens/updates PR `chore/update-claude-plugins` (hook changes flagged `needs-human-review`) |
| [`.github/workflows/pr-preview.yml`](../.github/workflows/pr-preview.yml) | `pull_request` (`opened`, `synchronize`, `reopened`, same-repo only) | GCP WIF, Artifact Registry, Cloud Run (`pr-N`) | Deploys zero-traffic preview (binds `IBKR_ENCRYPTION_KEY` when `IBKR_ENCRYPTION_KEY_SECRET` is set, else `--clear-secrets`), isolated `pr-previews/pr-N` prefixes, and asserts `/health` `200` + `/api/v1/portfolio` & `/api/v1/ibkr/status` `401 AUTH_REQUIRED`; discovers the matching `fractanomics-front-*` Cloud Run URLs (plus optional `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` repo vars) and deploys them as `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` so the CSRF Origin check accepts the browser Origin (nginx rewrites `Host`; `*` is never honored) |
| [`.github/workflows/pr-preview-cleanup.yml`](../.github/workflows/pr-preview-cleanup.yml) | `pull_request` (`closed`, same-repo only) | GCP WIF, Cloud Run, GitHub PR Comments API | Removes `pr-N` Cloud Run traffic tag when the PR closes |
| [`.github/workflows/deploy-cert.yml`](../.github/workflows/deploy-cert.yml) | `push` (`main`), `workflow_dispatch` (env: `cert`) | GCP WIF, Artifact Registry, Cloud Run Service & Jobs, GCS (`HISTORY_GCS_BUCKET` + `AUTH_GCS_BUCKET`) | Builds digest, deploys `fractanomics-back-cert` (binds `IBKR_ENCRYPTION_KEY` when `IBKR_ENCRYPTION_KEY_SECRET` is set, else `--clear-secrets`) and routes 100% traffic to `status.latestCreatedRevisionName`; discovers the matching `fractanomics-front-*` Cloud Run URLs (plus optional `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` repo vars) for CSRF allow-listing; verifies `401 AUTH_REQUIRED` on `/api/v1/portfolio` & `/api/v1/ibkr/status`, foreign Origin gets `403 CSRF_REJECTED`, frontend Origin gets `401`/`429` when `AUTH_GCS_BUCKET` is set, and runs sync + recent-entries precompute jobs (`02:05 UTC` daily) |
| [`.github/workflows/promote-prod.yml`](../.github/workflows/promote-prod.yml) | `workflow_dispatch` (env: `prod` manual approval) | GCP WIF, Artifact Registry, Cloud Run Service & Jobs, GCS (`HISTORY_GCS_BUCKET` + `AUTH_GCS_BUCKET`) | Promotes verified `cert` digest to `prod` with zero rebuild (binds `IBKR_ENCRYPTION_KEY` when `IBKR_ENCRYPTION_KEY_SECRET` is set, else `--clear-secrets`), and routes 100% traffic to `status.latestCreatedRevisionName`; discovers `fractanomics-front-prod` URLs for CSRF allow-listing; verifies `401 AUTH_REQUIRED` on `/api/v1/portfolio` & `/api/v1/ibkr/status`, foreign Origin gets `403 CSRF_REJECTED`, frontend Origin gets `401`/`429` when `AUTH_GCS_BUCKET` is set, and promotes sync + recent-entries precompute jobs (`02:10 UTC` daily) |
| [`infra/bootstrap-gcp-github.sh`](../infra/bootstrap-gcp-github.sh) & [`infra/bootstrap-gcp-github.ps1`](../infra/bootstrap-gcp-github.ps1) | Manual operator run (`gcloud` + `gh`) | GCP APIs (`run`, `artifactregistry`, `storage`, `cloudscheduler`, `iam`, `iamcredentials`, `cloudresourcemanager`), GitHub REST API | Bootstraps GCP/GitHub infra, market bucket, dedicated private `fractanomics-auth-*` bucket (runtime SA only), and repo variables (`AUTH_GCS_BUCKET`, etc.) |
| [`app/cli/seed_user.py`](../app/cli/seed_user.py) & [`app/cli/set_password.py`](../app/cli/set_password.py) | Manual operator CLI (`python -m app.cli.seed_user` / `set_password`) | `AUTH_GCS_BUCKET` / `AUTH_LOCAL_DIR` | Idempotently seeds portal users and sets/resets Argon2id passwords via masked interactive prompt or `--password-stdin` (no email service, no committed passwords) |
| [`app/precompute_entries.py`](../app/precompute_entries.py) | Cloud Scheduler (`02:05` / `02:10 UTC`), post-deploy workflows, manual CLI (`python -m app.precompute_entries`) | `HISTORY_GCS_BUCKET` / `HISTORY_LOCAL_DIR` (`candles/1D` -> `candles-ondemand/recent-entries/1D`) | Scans the curated universe off the live web request path and persists dated + `latest` Recent Entries snapshots |
| [`scripts/refresh_constituents.py`](../scripts/refresh_constituents.py) | Manual CLI (`--verify-yahoo`, `--enrich-market-cap-only`) | `yfiua.github.io`, Wikipedia, Global X HK, Yahoo Finance | Refreshes static `app/data/constituents/*.json` registries |
