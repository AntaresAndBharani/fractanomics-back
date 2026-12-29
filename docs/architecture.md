# Architecture & Infrastructure — `fractanomics-back`

> Canonical system, runtime, cloud infrastructure, and CI/CD delivery documentation for `fractanomics-back` (synchronized under Global Rule 4).

## Overview

`fractanomics-back` is a Python 3.12 + FastAPI market-data, asset-discovery, and authenticated workspace portfolio service for the Fractanomics trading terminal deployed on Google Cloud Run (`europe-west1`). All market, strategy, and portfolio endpoints require a valid session cookie (`__Host-fractanomics_session` in cert/prod) backed by Argon2id password hashes, SHA-256 hashed opaque session/reset tokens, persistent lockout/cooldown state in a dedicated private GCS bucket (`AUTH_GCS_BUCKET`), and Resend HTTPS password-reset email delivery (`RESEND_API_KEY` + `AUTH_EMAIL_FROM` from Secret Manager). It maintains canonical full-history daily (`1D`) OHLCV snapshots across **110 core instruments** plus **1,538 deduplicated curated constituent stocks** across 12 headline indices packaged in `app/data/constituents/*.json`. Core assets refresh daily via `fractanomics-back-sync-{cert,prod}` (`00:15 UTC`), while constituent stocks refresh via a dedicated **10-shard Cloud Run Job** (`fractanomics-back-sync-stocks-{cert,prod}`, `parallelism=4`, staggered `00:30` / `01:00 UTC`). Account-owned workspace portfolios & synced watchlists (`GET`/`PUT /api/v1/portfolio`) use GCS `ifGenerationMatch` optimistic concurrency keyed by `sha256("account:" + user_id)` with one-time authenticated migration (`POST /api/v1/portfolio/import-legacy`).

## View 1 — Runtime & Cloud Infrastructure

```mermaid
flowchart LR
  subgraph Consumers["Callers & Edge Proxy"]
    FrontProxy["fractanomics-front (Nginx /api Reverse Proxy)"]
    DirectClient["Direct HTTPS Caller (/health, /api/v1/*)"]
    Scheduler["Cloud Scheduler (00:15 UTC Daily)"]
    SeedCLI["Operator CLI (python -m app.cli.seed_user)"]
  end

  subgraph CloudRunApi["Cloud Run Service: fractanomics-back-cert / prod (1Gi)"]
    FastAPIApp["FastAPI App (app/main.py + SelectiveGZip + CORS + CSRF + 256KiB Cap)"]
    AuthSvc["AuthService (app/services/auth_service.py, Argon2id + CAS Lockout + Reset)"]
    AuthStore["GcsAuthStore / LocalFileAuthStore (auth/*)"]
    AuthMailer["ResendMailer / ConsoleMailer (app/auth/mailer.py)"]
    MarketSvc["MarketService (catalog, scoped quotes, search, lazy on-demand)"]
    HorizonSvc["HorizonService (app/services/horizon_service.py, Norm200 + Brent XIRR NDJSON)"]
    RecentSvc["RecentEntriesService (app/services/recent_entries_service.py, Norm200 recent entries + pending signals NDJSON)"]
    PortfolioSvc["PortfolioService (app/services/portfolio_service.py, Account Key + CAS)"]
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

  subgraph AuthStorage["Private Auth Bucket (fractanomics-auth-*)"]
    AuthObjects["{env}/auth/ (users, hashed indexes, sessions, resets)"]
  end

  subgraph GCPStorage["Google Cloud Storage (europe-west1)"]
    CandlePrefix["{env}/candles/1D/{SYMBOL}.json.gz"]
    OnDemandPrefix["{ondemand_prefix}/candles-ondemand/1D/{SYMBOL}.json.gz (+ 30d TTL)"]
    BundlePrefix["{ondemand_prefix}/candles-ondemand/bundles/1D/{scope}.json.gz (+ 30d TTL)"]
    HorizonPrefix["{ondemand_prefix}/candles-ondemand/horizons/1D/{sha256}.json.gz (+ 30d TTL)"]
    RecentPrefix["{ondemand_prefix}/candles-ondemand/recent-entries/1D/{sha256}.json.gz (+ 30d TTL)"]
    PortfolioPrefix["{portfolio_prefix}/portfolios/{sha256}.json (+ 14d pr-previews TTL)"]
  end

  subgraph External["External APIs & Secret Manager"]
    ResendAPI["Resend HTTPS API (api.resend.com/emails)"]
    SecretMgr["GCP Secret Manager (RESEND_API_KEY, AUTH_EMAIL_FROM)"]
    YahooAPI["Yahoo Finance API (query1 -> query2 + fc.yahoo.com)"]
    BinanceAPI["Binance Public REST API (api.binance.com -> data-api.binance.vision)"]
  end

  FrontProxy -->|"HTTPS /api/* (HttpOnly session cookie, GZip JSON, NDJSON /stream bypass, If-Match, ETag)"| FastAPIApp
  DirectClient -->|"HTTPS (/health, /api/v1/health, /api/v1/auth/*)"| FastAPIApp
  FastAPIApp -->|"Session auth, login, lockout, reset, change-password"| AuthSvc
  AuthSvc -->|"CAS reads/writes (ifGenerationMatch)"| AuthStore
  AuthSvc -->|"Password reset links"| AuthMailer
  AuthMailer -->|"HTTPS POST Bearer RESEND_API_KEY"| ResendAPI
  SecretMgr -.->|"Cloud Run --set-secrets injection"| AuthMailer
  SeedCLI -->|"Idempotent user creation (unusable random hash)"| AuthStore
  AuthStore --> TokenProv
  AuthStore -->|"HTTPS GET/POST/DELETE (runtime SA only)"| AuthObjects
  FastAPIApp -->|"Authenticated Catalog / Quotes / Search / Candles / Bundles"| MarketSvc
  FastAPIApp -->|"Authenticated unbuffered NDJSON stream"| HorizonSvc
  FastAPIApp -->|"Authenticated account-owned CAS read/write & legacy import"| PortfolioSvc
  HorizonSvc -->|"Direct snapshot reads (bypasses _daily_cache)"| MarketSvc
  HorizonSvc -->|"Horizon LRU + gzipped payload cache"| StoreHorizons
  FastAPIApp -->|"Authenticated unbuffered NDJSON stream"| RecentSvc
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
| `fractanomics-back-cert` / `fractanomics-back-prod` | Google Cloud Run Service (`europe-west1`, `1Gi` RAM, `python:3.12-slim` non-root container) | Cloud Run `--allow-unauthenticated` (app-level `require_authenticated_user` enforces HttpOnly cookie session on all market/strategy/portfolio routes); SA `BACK_RUNTIME_SERVICE_ACCOUNT`; Secret Manager secrets `RESEND_API_KEY`, `AUTH_EMAIL_FROM` (injected via `--set-secrets` when `AUTH_SECRETS_ENABLED=true`); env vars `APP_ENV`, `CORS_ORIGINS`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `HISTORY_LOCAL_DIR`, `ONDEMAND_GCS_PREFIX`, `ONDEMAND_HISTORY_TTL_SECONDS`, `ONDEMAND_HTTP_TIMEOUT_SECONDS`, `PORTFOLIO_GCS_BUCKET`, `PORTFOLIO_GCS_PREFIX`, `PORTFOLIO_LOCAL_DIR`, `PORTFOLIO_MAX_BYTES`, `AUTH_GCS_BUCKET`, `AUTH_GCS_PREFIX`, `AUTH_LOCAL_DIR`, `AUTH_SESSION_TTL_SECONDS`, `AUTH_REMEMBER_TTL_SECONDS`, `AUTH_RESET_TTL_SECONDS`, `AUTH_MAX_FAILED_ATTEMPTS`, `AUTH_LOCKOUT_SECONDS`, `AUTH_RESET_COOLDOWN_SECONDS`, `AUTH_RESET_MAX_PER_HOUR`, `APP_PUBLIC_BASE_URL`, `QUOTE_TTL_SECONDS`, `QUOTE_CONCURRENCY`, `QUOTE_CACHE_MAX_ENTRIES`, `DAILY_CACHE_MAX_ENTRIES`, `DERIVED_CACHE_MAX_ENTRIES`, `SEARCH_CACHE_TTL_SECONDS`, `BUNDLE_BUILD_CONCURRENCY`, `BUNDLE_PART_SIZE`, `BUNDLE_SYNC_WINDOW_END_HOUR_UTC`, `BUNDLE_SYNC_WINDOW_TTL_SECONDS`, `BUNDLE_REFRESH_COOLDOWN_SECONDS`, `HORIZON_CONCURRENCY`, `HORIZON_CACHE_MAX_ENTRIES`, `RECENT_ENTRIES_CONCURRENCY`, `RECENT_ENTRIES_CACHE_MAX_ENTRIES`, `RECENT_ENTRIES_REFRESH_COOLDOWN_SECONDS`, `BINANCE_BASE_URLS`, `LOG_LEVEL` | Scales to zero (`--min-instances=0`), max instances (`3` cert / `5` prod); CSRF `Origin`/`Referer` checks on state-changing routes; `private, max-age=300` on bundles & `no-store` on all auth/portfolio responses; `_SelectiveGZipMiddleware` (bypasses `/stream`) before `CORSMiddleware` (`GET`, `POST`, `PUT`, `DELETE`, `OPTIONS`) | Serves public `/health`, `/api/v1/health`, `/api/v1/auth/{login,logout,forgot-password,reset-password}`, and authenticated `/api/v1/auth/{me,logout-all,change-password}`, market, strategy stream, and portfolio APIs |
| `fractanomics-auth-<project>` | Google Cloud Storage (`europe-west1`) | IAM strictly restricted to `BACK_RUNTIME_SERVICE_ACCOUNT` (`roles/storage.objectUser`); zero access for `SYNC_RUNNER_SERVICE_ACCOUNT` | Uniform bucket-level access + public-access-prevention; never shared with `HISTORY_GCS_BUCKET`; stores Argon2id hashes, SHA-256 lookup indexes, hashed opaque sessions & single-use reset tokens via `ifGenerationMatch` CAS | Persistent auth identity, lockout counters, sessions, and reset tokens surviving scale-to-zero |
| Resend Email API | External HTTPS API (`api.resend.com/emails`) | Bearer token from Secret Manager (`RESEND_API_KEY`) + verified sender (`AUTH_EMAIL_FROM`) | Async `httpx` POST (10s timeout); `ConsoleMailer` used in `local`/`test`; `NullMailer` fails safely with `503 EMAIL_UNAVAILABLE` if unconfigured in cert/prod | Sends single-use 30-minute password reset links |
| GCP Secret Manager | Google Cloud Secret Manager | `roles/secretmanager.secretAccessor` granted strictly to `BACK_RUNTIME_SERVICE_ACCOUNT`; secrets `resend-api-key`, `auth-email-from` | Values never committed to git or logs; wired optionally via `AUTH_SECRETS_ENABLED=true` | Injects transactional email credentials at Cloud Run runtime |
| `fractanomics-back-sync-cert` / `fractanomics-back-sync-prod` | Google Cloud Run Job (`europe-west1`, `1Gi` RAM, same immutable image, `python -m app.sync`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT` (`roles/storage.objectUser` on market-data bucket only + `roles/run.invoker`); env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_HTTP_TIMEOUT_SECONDS`, `SYNC_CONCURRENCY` | `900s` task timeout, `2` retries, `Semaphore(6)` bounded concurrency, closed-bar enforcement, exchange-local calendar alignment, `12d` holiday gap tolerance, split-divergence self-heal, Core 5 + `20%` failure exit policy | Performs full `1D` backfill and daily incremental merges across all 110 core instruments |
| `fractanomics-back-sync-stocks-cert` / `fractanomics-back-sync-stocks-prod` | Google Cloud Run Job (`europe-west1`, `1Gi` RAM, `tasks=10`, `parallelism=4`, `python -m app.sync --scope stocks`) | SA `SYNC_RUNNER_SERVICE_ACCOUNT`; env vars `APP_ENV`, `HISTORY_GCS_BUCKET`, `HISTORY_GCS_PREFIX`, `SYNC_CONCURRENCY=2`, `SYNC_REQUEST_DELAY_SECONDS=0.25`, `SYNC_MAX_RETRIES=3` | `1800s` task timeout, modulo sharding, request pacing with jitter, exponential retry backoff, `20%` per-shard failure tolerance | Daily pre-sync of all 1,538 curated index constituent stocks into `{env}/candles/1D/` |
| `fractanomics-sync-{cert,prod}-daily` & `fractanomics-sync-stocks-{cert,prod}-daily` | Google Cloud Scheduler (`europe-west1`) | OAuth2 token generated as `SYNC_RUNNER_SERVICE_ACCOUNT` | Core: `15 0 * * *` UTC; Stocks cert: `30 0 * * *` UTC; Stocks prod: `0 1 * * *` UTC | Triggers core and sharded stock `1D` history sync jobs automatically |
| `fractanomics-market-data-<project>` | Google Cloud Storage (`europe-west1`) | IAM via GCE Metadata Server (`GcsTokenProvider`; optional local `GCS_ACCESS_TOKEN` or `HISTORY_LOCAL_DIR` / `PORTFOLIO_LOCAL_DIR`) | Uniform bucket-level access + public-access-prevention; `14d` `pr-previews/` & `30d` `candles-ondemand/` delete lifecycles; `ifGenerationMatch` CAS for portfolios | Persists curated `1D` snapshots, on-demand snapshots, bundles, horizon caches, recent-entries caches, and account-keyed portfolio JSON |
| Bounded In-Memory `TtlStaleCache`, `_DerivedCache`, `HorizonService`, `RecentEntriesService` LRU & `InMemoryRateLimiter` | Process memory inside Cloud Run container | None | Bounded `OrderedDict` LRU caches + bounded sliding-window IP/cooldown limiter (`max_keys=2048`) | Prevents OOM, enables fast resampling, and blunts burst auth abuse before GCS |
| Yahoo Finance Chart & Search API | External public HTTP API (`query1.finance.yahoo.com`, `query2.finance.yahoo.com`, `fc.yahoo.com`) | None (keyless public endpoint) | `Semaphore(12)` quote concurrency + failover + crumb retry; `GBp`/`GBX` -> `GBP` normalization | Watchlist quotes, full daily history, and filtered asset discovery |
| Binance Public REST API | External public HTTP API (`api.binance.com`, `data-api.binance.vision`) | None (keyless public endpoint) | Automatic mirror failover on HTTP != 200; batch `/ticker/24hr` quotes; cached `SPOT` `USDT` `exchangeInfo` | Crypto watchlist batch quotes, 35-day `1D` tail reconciliation, and discovery |

### Functionality → System Call Matrix

| Functionality / User Flow | Entry Point | Target System | When Called / Trigger | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Service health & smoke probe | `health` / `api_health` ([`app/main.py`](../app/main.py)) | FastAPI process | `GET /health` or `GET /api/v1/health` (Cloud Run, CI smoke tests, Nginx probe) | Confirms container readiness and active environment (`local`, `cert`, `prod`) |
| Session login & remember-me | `auth_login` -> `AuthService.authenticate` ([`app/services/auth_service.py`](../app/services/auth_service.py)) | `GcsAuthStore` / `LocalFileAuthStore` + `InMemoryRateLimiter` | `POST /api/v1/auth/login` | Verifies Argon2id hash (dummy verify on missing user), enforces persistent 5-attempt/15-min lockout, issues HttpOnly session cookie (`24h` or `30d`), `Cache-Control: no-store` |
| Session check / logout / logout-all | `auth_me` / `auth_logout` / `auth_logout_all` ([`app/main.py`](../app/main.py)) | `GcsAuthStore` / `LocalFileAuthStore` | `GET /api/v1/auth/me`, `POST /api/v1/auth/logout`, `POST /api/v1/auth/logout-all` | Validates active session cookie (`session_version` match), deletes single session, or increments `session_version` to revoke every device |
| Forgot & reset password link flow | `auth_forgot_password` / `auth_reset_password` ([`app/services/auth_service.py`](../app/services/auth_service.py)) | `GcsAuthStore` + `ResendMailer` / `ConsoleMailer` | `POST /api/v1/auth/forgot-password`, `POST /api/v1/auth/reset-password` | Non-enumerating 60s-cooldown reset link (SHA-256 hashed, 30m TTL, single-use CAS consumption) that updates Argon2id hash and revokes all sessions |
| Authenticated password change | `auth_change_password` ([`app/services/auth_service.py`](../app/services/auth_service.py)) | `GcsAuthStore` / `LocalFileAuthStore` | `POST /api/v1/auth/change-password` | Applies per-IP rate limit (`429 RATE_LIMITED`), verifies current password, enforces strength policy, increments `session_version`, and rotates cookie so only current device stays signed in |
| Idempotent operator user seed | `main` ([`app/cli/seed_user.py`](../app/cli/seed_user.py)) | `GcsAuthStore` / `LocalFileAuthStore` | Manual operator run (`python -m app.cli.seed_user --username <username> --email ...`) | Creates account with unusable random Argon2id hash so initial password is set via Forgot Password |
| Curated catalog bootstrap | `get_markets_catalog` -> `MarketService.get_catalog` ([`app/services/market_service.py`](../app/services/market_service.py)) | In-memory `ALL_CURATED_INSTRUMENTS` | `GET /api/v1/markets/catalog` (auth required) | Returns 110 core instruments + 1,538 constituent stocks with metadata |
| Keyless multi-asset discovery | `search_markets` -> `MarketService.search_markets` ([`app/services/market_service.py`](../app/services/market_service.py)) | Curated catalog + `TtlStaleCache` -> Yahoo & Binance | `GET /api/v1/markets/search?q=...` (auth required) | Relevance-ranked curated and eligible non-curated search |
| Scoped or core watchlist quotes | `list_markets` -> `MarketService.get_markets_summary` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance & Yahoo Finance | `GET /api/v1/markets?symbols=...` (auth required) | Live prices & normalized currencies for scoped or core symbols |
| Full-history OHLCV chart series (`1D`–`3Y`) | `get_market_candles` -> `MarketService.get_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> `GcsCandleStore` + `resample_daily_candles` | `GET /api/v1/markets/{symbol}/candles?interval=...` (auth required) | Serves curated or lazy on-demand resampled OHLCV bars |
| Curated market `1D` candle bundle | `get_market_candles_bundle` -> `MarketService.get_candles_bundle` ([`app/services/market_service.py`](../app/services/market_service.py)) | `GcsBundleStore` + `GcsCandleStore` | `GET /api/v1/markets/candles/bundle?scope=...` (auth required; `Cache-Control: private, max-age=300`) | Pre-gzipped compact-tuple `1D` bundles chunked at 75 symbols/part |
| Multi-Horizon Buy & Hold Profit stream | `stream_buy_hold_horizons` -> `HorizonService.stream_horizons` ([`app/services/horizon_service.py`](../app/services/horizon_service.py)) | `GcsHorizonStore` + `MarketService.load_daily_snapshot_for_strategy` | `POST /api/v1/strategies/buy-hold-horizons/stream` (auth required) | Unbuffered NDJSON stream of 7 Jan-1 Norm200 horizons |
| Recent Strategy Entries scan | `stream_recent_entries` -> `RecentEntriesService.stream_recent_entries` ([`app/services/recent_entries_service.py`](../app/services/recent_entries_service.py)) | `GcsHorizonStore` + tail-slice `GcsCandleStore.load_daily_tail` | `POST /api/v1/strategies/recent-entries/stream` (auth required) | Unbuffered NDJSON stream of recent entries & pending signals |
| Account-owned portfolio load & save | `get_portfolio` / `put_portfolio` -> `PortfolioService` ([`app/services/portfolio_service.py`](../app/services/portfolio_service.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `GET`/`PUT /api/v1/portfolio` (auth required; `key_hash = sha256("account:" + user_id)`) | Loads/saves account portfolio & watchlists with `ifGenerationMatch` CAS, `256 KiB` cap, and `Cache-Control: no-store` |
| One-time legacy portfolio import | `import_legacy_portfolio` ([`app/main.py`](../app/main.py)) | `GcsPortfolioStore` / `LocalFilePortfolioStore` | `POST /api/v1/portfolio/import-legacy` (auth required + legacy `X-Portfolio-Key`) | Copies legacy pairing-key portfolio into authenticated account strictly once when account has no saved portfolio (`409` if already populated) |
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
    Secrets["Secret Manager (resend-api-key, auth-email-from)"]
    RunCert["Cloud Run Service + Sync Job + Scheduler (cert)"]
    RunProd["Cloud Run Service + Sync Job + Scheduler (prod)"]
  end

  Bootstrap -->|"Provisions IAM/WIF, AR, Market & Auth Buckets, Secret Manager, SAs & Vars"| WIF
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
  Preview -->|"Deploy pr-N (401 smoke check)"| RunCert
  DeployCert -->|"Deploy service + optional --set-secrets + sync jobs"| RunCert
  PromoteProd -->|"Promote service + optional --set-secrets + sync jobs"| RunProd
  RunCert -->|"cert/candles/*, cert/candles-ondemand/*, cert/portfolios/*, pr-previews/*"| GCS
  RunProd -->|"prod/candles/*, prod/candles-ondemand/*, prod/portfolios/*"| GCS
  RunCert -->|"cert/auth/*, pr-previews/*/auth/*"| AuthGCS
  RunProd -->|"prod/auth/*"| AuthGCS
  Secrets -.->|"--set-secrets (when AUTH_SECRETS_ENABLED=true)"| RunCert
  Secrets -.->|"--set-secrets (when AUTH_SECRETS_ENABLED=true)"| RunProd
```

### Automation & Pipeline Matrix

| Workflow / Script | Trigger / Schedule | External Systems Called | Purpose |
| :--- | :--- | :--- | :--- |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (`CI`) | `pull_request` (`main`), `push` (`main`), `workflow_dispatch` | GitHub Actions, PyPI (cached pip), local Docker build | Enforces `ruff`, `mypy`, `pytest`, bootstrap script syntax/dry-run, Docker build, and packaged constituent smoke check |
| [`.github/workflows/claude.yml`](../.github/workflows/claude.yml) (`Claude Code`) | `issue_comment`, `pull_request_review_comment`, `pull_request_review`, `issues` (when mentioning `@claude`) | Anthropic API via `anthropics/claude-code-action@v1` (`CLAUDE_CODE_OAUTH_TOKEN`), GitHub API | Runs interactive `@claude` assistant with the vendored `.claude/plugins` marketplace (`code-review`, `pr-review-toolkit`, `security-guidance`, `code-simplifier`, `claude-md-management`, `feature-dev`, `commit-commands`) |
| [`.github/workflows/pr-review.yml`](../.github/workflows/pr-review.yml) (`PR Review`) + [`.github/workflows/prompts/pr-review.md`](../.github/workflows/prompts/pr-review.md) | `pull_request` (`opened`, `synchronize`, `ready_for_review`, `reopened`, non-draft), `workflow_dispatch` | Anthropic API (`CLAUDE_CODE_OAUTH_TOKEN`), GitHub REST/PR API (`ORCHESTRATION_PAT` / `GITHUB_TOKEN`) | Automated PR review with `[skip pr-review]` auto-fix, CI + Preview gating, and squash-merge; loads vendored review plugins (`code-review`, `pr-review-toolkit`, `security-guidance`, `code-simplifier`, `claude-md-management`) |
| [`.github/workflows/security-review.yml`](../.github/workflows/security-review.yml) (`Security Review`) | `schedule` (`0 6 * * 1,3,5` UTC), `workflow_dispatch` | Anthropic API (`CLAUDE_CODE_OAUTH_TOKEN`), PyPI (`pip-audit`), GitHub API | Automated security audit & remediation PRs; loads vendored `security-guidance` (pattern rules only) |
| [`.github/workflows/update-claude-plugins.yml`](../.github/workflows/update-claude-plugins.yml) (`Update Claude Plugins`) + [`sync_claude_plugins.py`](../.github/workflows/scripts/sync_claude_plugins.py) | `schedule` (`0 5 * * 0` UTC), `workflow_dispatch` (`dry_run`, `target_ref`) | GitHub API/tarball of `anthropics/claude-plugins-official`, GitHub PR API (`ORCHESTRATION_PAT` / `GITHUB_TOKEN`) | Refreshes the vendored `.claude/plugins/` marketplace, verifies SHA-256 manifest, and opens/updates PR `chore/update-claude-plugins` (hook changes flagged `needs-human-review`) |
| [`.github/workflows/pr-preview.yml`](../.github/workflows/pr-preview.yml) | `pull_request` (`opened`, `synchronize`, `reopened`, same-repo only) | GCP WIF, Artifact Registry, Cloud Run (`pr-N`), Secret Manager (optional) | Deploys zero-traffic preview with isolated `pr-previews/pr-N` prefixes and asserts `/health` `200` + `/api/v1/portfolio` `401 AUTH_REQUIRED`; discovers the matching `fractanomics-front-*` Cloud Run URLs (plus optional `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` repo vars) and deploys them as `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` so the CSRF Origin check accepts the browser Origin (nginx rewrites `Host`; `*` is never honored) |
| [`.github/workflows/pr-preview-cleanup.yml`](../.github/workflows/pr-preview-cleanup.yml) | `pull_request` (`closed`, same-repo only) | GCP WIF, Cloud Run, GitHub PR Comments API | Removes `pr-N` Cloud Run traffic tag when the PR closes |
| [`.github/workflows/deploy-cert.yml`](../.github/workflows/deploy-cert.yml) | `push` (`main`), `workflow_dispatch` (env: `cert`) | GCP WIF, Artifact Registry, Cloud Run Service & Jobs, Secret Manager (optional), GCS (`HISTORY_GCS_BUCKET` + `AUTH_GCS_BUCKET`) | Builds digest, deploys `fractanomics-back-cert` with auth env vars, verifies `401 AUTH_REQUIRED` on `/api/v1/portfolio` and `/api/v1/markets/US500/candles`, and runs sync jobs; discovers the matching `fractanomics-front-*` Cloud Run URLs (plus optional `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` repo vars) and deploys them as `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` so the CSRF Origin check accepts the browser Origin (nginx rewrites `Host`; `*` is never honored); asserts a foreign Origin gets `403 CSRF_REJECTED` and the frontend Origin is not rejected |
| [`.github/workflows/promote-prod.yml`](../.github/workflows/promote-prod.yml) | `workflow_dispatch` (env: `prod` manual approval) | GCP WIF, Artifact Registry, Cloud Run Service & Jobs, Secret Manager (optional), GCS (`HISTORY_GCS_BUCKET` + `AUTH_GCS_BUCKET`) | Promotes verified `cert` digest to `prod` with zero rebuild, verifies `401 AUTH_REQUIRED` on `/api/v1/portfolio`, and promotes sync jobs; discovers the matching `fractanomics-front-*` Cloud Run URLs (plus optional `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` repo vars) and deploys them as `APP_PUBLIC_BASE_URL` / `CORS_ORIGINS` so the CSRF Origin check accepts the browser Origin (nginx rewrites `Host`; `*` is never honored); asserts a foreign Origin gets `403 CSRF_REJECTED` and the frontend Origin is not rejected |
| [`infra/bootstrap-gcp-github.sh`](../infra/bootstrap-gcp-github.sh) & [`infra/bootstrap-gcp-github.ps1`](../infra/bootstrap-gcp-github.ps1) | Manual operator run (`gcloud` + `gh`) | GCP APIs (`run`, `artifactregistry`, `storage`, `cloudscheduler`, `secretmanager`, `iam`, `iamcredentials`, `cloudresourcemanager`), GitHub REST API | Bootstraps GCP/GitHub infra, market bucket, dedicated private `fractanomics-auth-*` bucket (runtime SA only), Secret Manager placeholders (`resend-api-key`, `auth-email-from`), and repo variables (`AUTH_GCS_BUCKET`, etc.) |
| [`app/cli/seed_user.py`](../app/cli/seed_user.py) | Manual operator CLI (`python -m app.cli.seed_user`) | `AUTH_GCS_BUCKET` / `AUTH_LOCAL_DIR` | Idempotently seeds portal user with unusable random Argon2id hash (no committed passwords) |
| [`scripts/refresh_constituents.py`](../scripts/refresh_constituents.py) | Manual CLI (`--verify-yahoo`, `--enrich-market-cap-only`) | `yfiua.github.io`, Wikipedia, Global X HK, Yahoo Finance | Refreshes static `app/data/constituents/*.json` registries |
