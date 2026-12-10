# Architecture & Infrastructure — `fractanomics-back`

> Canonical system, runtime, cloud infrastructure, and CI/CD delivery documentation for `fractanomics-back` (synchronized under Global Rule 4).

## Overview

`fractanomics-back` is a stateless Python 3.12 + FastAPI market-data proxy and normalization service for the Fractanomics trading terminal. It serves watchlist quote summaries and normalized OHLCV candle series for core indices, precious metals, and Bitcoin (`US500`, `US100`, `XAUUSD`, `XAGUSD`, `BTCUSD`) using keyless upstream sources with single-flight TTL caching, UTC-aligned `4H` resampling, automatic provider failover, and stale-on-error resilience.

## View 1 — Runtime & Cloud Infrastructure

```mermaid
flowchart LR
  subgraph Consumers["Callers & Edge Proxy"]
    FrontProxy["fractanomics-front (Nginx /api Reverse Proxy)"]
    DirectClient["Direct HTTPS Caller (/health, /docs, /api/v1/*)"]
  end

  subgraph CloudRun["Google Cloud Run (europe-west1)"]
    FastAPIApp["FastAPI App (app/main.py, Uvicorn :8080)"]
    MarketSvc["MarketService (app/services/market_service.py)"]
    Cache["TtlStaleCache (app/cache.py, Single-Flight + 24h Stale)"]
    Resampler["4H Resampler (app/providers/resample.py)"]
    YahooProv["YahooFinanceProvider (app/providers/yahoo.py)"]
    BinanceProv["BinanceProvider (app/providers/binance.py)"]
  end

  subgraph Upstreams["External Market Data APIs"]
    YahooAPI["Yahoo Finance v8 Chart API (query1 -> query2)"]
    BinanceAPI["Binance Public REST API (api.binance.com)"]
  end

  FrontProxy -->|"HTTPS /api/* (Unauthenticated Cloud Run)"| FastAPIApp
  DirectClient -->|"HTTPS (cert verification / OpenAPI)"| FastAPIApp
  FastAPIApp -->|"Async service call"| MarketSvc
  MarketSvc -->|"Per-key asyncio.Lock + TTL"| Cache
  MarketSvc -->|"Primary: BTCUSDT"| BinanceProv
  MarketSvc -->|"Primary: ES=F, NQ=F, GC=F, SI=F | Fallback: BTC-USD"| YahooProv
  YahooProv -->|"1H -> 4H UTC buckets"| Resampler
  YahooProv -->|"HTTPS GET (8s timeout)"| YahooAPI
  BinanceProv -->|"HTTPS GET (8s timeout)"| BinanceAPI
```

### System & Infrastructure Inventory

| System | Hosting / Provider | Auth / Secret Names | Guardrails / Notes | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `fractanomics-back-cert` / `fractanomics-back-prod` | Google Cloud Run (`europe-west1`, `python:3.12-slim` non-root container) | Public `--allow-unauthenticated` (V1); runtime env vars `APP_ENV`, `CORS_ORIGINS`, `HTTP_TIMEOUT_SECONDS`, `QUOTE_TTL_SECONDS`, `STALE_MAX_AGE_SECONDS`, `YAHOO_BASE_URLS`, `BINANCE_BASE_URL`, `LOG_LEVEL` | Scales to zero (`--min-instances=0`), bounded max instances (`3` cert / `5` prod), 8s upstream timeout, stateless | Hosts FastAPI REST API and `/docs` |
| In-Memory `TtlStaleCache` | Process memory inside Cloud Run container | None | Per-key `asyncio.Lock` single-flight deduplication; TTLs (`30s` quotes, `45s` `15m`, `120s` `1H`/`4H`, `300s` `1D`, `600s` `1W`); `24h` stale-on-error window | Shields keyless upstreams from rate limits and preserves availability during transient outages |
| Yahoo Finance v8 Chart API | External public HTTP API (`query1.finance.yahoo.com`, `query2.finance.yahoo.com`, `fc.yahoo.com`) | None (keyless public endpoint) | `Mozilla/5.0` UA + host failover `query1` -> `query2` + lazy `fc.yahoo.com` cookie/crumb retry on 401/429; `4H` resampled from `60m` | Primary feed for `ES=F`, `NQ=F`, `GC=F`, `SI=F` and fallback `BTC-USD` |
| Binance Public REST API | External public HTTP API (`api.binance.com`) | None (keyless public endpoint) | Cloud Run deployed in `europe-west1` to avoid US IP restrictions; automatic failover to Yahoo `BTC-USD` on non-200/timeout | Primary 24/7 feed for `BTCUSD` (`BTCUSDT`) |

### Functionality → System Call Matrix

| Functionality / User Flow | Entry Point | Target System | When Called / Trigger | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| Service health & smoke probe | `health` / `api_health` ([`app/main.py`](../app/main.py)) | FastAPI process | `GET /health` or `GET /api/v1/health` (Cloud Run, CI smoke tests, Nginx probe) | Confirms container readiness and active environment (`local`, `cert`, `prod`) |
| Core watchlist quote summary | `list_markets` -> `MarketService.get_markets_summary` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance & Yahoo Finance APIs | `GET /api/v1/markets` (initial terminal load & 60s refresh) | Returns normalized price, change, and `%` change for all 5 instruments concurrently |
| Historical OHLCV chart series | `get_market_candles` -> `MarketService.get_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | `TtlStaleCache` -> Binance or Yahoo Finance (+ `resample_candles`) | `GET /api/v1/markets/{symbol}/candles?interval=...` | Returns sorted UTC epoch OHLCV candles (`15m`, `1H`, `4H`, `1D`, `1W`) with `stale` flag |
| BTCUSD automatic failover | `MarketService._load_quote` / `_load_candles` ([`app/services/market_service.py`](../app/services/market_service.py)) | `BinanceProvider` -> fallback `YahooFinanceProvider` | Whenever Binance returns HTTP != 200, timeout, or invalid JSON | Keeps `BTCUSD` charts available transparently across upstream disruptions |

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
    RunCert["Cloud Run: fractanomics-back-cert"]
    RunProd["Cloud Run: fractanomics-back-prod"]
  end

  Bootstrap -->|"Provisions IAM/WIF, AR, GitHub Vars & Rulesets"| WIF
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
  Preview -->|"Deploy tagged revision + JSON health"| RunCert
  DeployCert -->|"Deploy + update-traffic rev=100 + JSON health"| RunCert
  PromoteProd -->|"Resolve active cert rev digest + update-traffic rev=100"| RunProd
```

### Automation & Pipeline Matrix

| Workflow / Script | Trigger / Schedule | External Systems Called | Purpose |
| :--- | :--- | :--- | :--- |
| [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (`CI`) | `pull_request` (`main`), `push` (`main`), `workflow_dispatch` | GitHub Actions, PyPI (cached pip), local Docker build | Enforces `ruff`, `mypy`, `pytest`, bootstrap script syntax/dry-run, and Docker build |
| [`.github/workflows/pr-preview.yml`](../.github/workflows/pr-preview.yml) | `pull_request` (`opened`, `synchronize`, `reopened`, same-repo only) | GCP WIF (`WIF_PROVIDER`, `WIF_SERVICE_ACCOUNT`), Artifact Registry (`ARTIFACT_REGISTRY_REPO`), Cloud Run (`GCP_PROJECT_ID`, `GCP_REGION`), GitHub PR Comments API | Deploys zero-traffic `--tag pr-N` preview on `fractanomics-back-cert`, verifies JSON `/health` + `/api/v1/health`, and posts preview URL |
| [`.github/workflows/pr-preview-cleanup.yml`](../.github/workflows/pr-preview-cleanup.yml) | `pull_request` (`closed`, same-repo only) | GCP WIF, Cloud Run, GitHub PR Comments API | Removes `pr-N` Cloud Run traffic tag when the PR closes |
| [`.github/workflows/deploy-cert.yml`](../.github/workflows/deploy-cert.yml) | `push` (`main`), `workflow_dispatch` (env: `cert`) | GCP WIF, Artifact Registry, Cloud Run `fractanomics-back-cert` | Builds & pushes immutable `@sha256` digest, deploys `cert`, routes 100% traffic to the deployed revision (`--to-revisions`), and validates JSON `/health` and `/api/v1/health` |
| [`.github/workflows/promote-prod.yml`](../.github/workflows/promote-prod.yml) | `workflow_dispatch` (env: `prod` manual approval) | GCP WIF, Artifact Registry, Cloud Run `fractanomics-back-cert` & `fractanomics-back-prod` | Resolves the active serving (`percent > 0`) `cert` revision digest, promotes it to `prod` with zero rebuild, routes 100% traffic (`--to-revisions`), and verifies JSON `/health` and `/api/v1/health` |
| [`infra/bootstrap-gcp-github.sh`](../infra/bootstrap-gcp-github.sh) & [`infra/bootstrap-gcp-github.ps1`](../infra/bootstrap-gcp-github.ps1) | Manual operator run (`gcloud` + `gh`, zero `jq`) | GCP APIs (`run`, `artifactregistry`, `iam`, `iamcredentials`, `cloudresourcemanager`), GitHub REST API (`environments`, `variables`, `rulesets`) | Idempotently bootstraps GCP + GitHub trunk infrastructure for both `fractanomics-back` and `fractanomics-front` on Linux/macOS/Windows |
