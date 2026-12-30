# Fractanomics Back

**Python 3.12 + FastAPI** market-data service and scheduled daily history sync job for the Fractanomics trading terminal, deployed on **Google Cloud Run** (`europe-west1`).

## 🗺️ System & Infrastructure Architecture

See [`docs/architecture.md`](docs/architecture.md) for the canonical runtime, GCS storage, Cloud Run Job + Cloud Scheduler, system inventory, feature-to-system call matrix, and CI/CD delivery diagrams.

## Multi-Asset Universe (108 Curated + Keyless Live Search)

- **Global Indices (24):** `US500`, `US100`, `US30`, `US2000`, `VIX`, `IBEX35`, `DAX40`, `ESTX50`, `CAC40`, `FTSE100`, `SMI`, `FTSEMIB`, `AEX`, `HSI`, `HSCEI`, `SSEC`, `SZSE`, `NIKKEI225`, `KOSPI`, `NIFTY50`, `TAIEX`, `ASX200`, `BOVESPA`, `TSX`
- **Commodities Continuous Futures (25):** `XAUUSD`, `XAGUSD`, `XPTUSD`, `XPDUSD`, `COPPER`, `ALUMINUM`, `NATGAS` (`NG=F`), `WTI`, `BRENT`, `HEATOIL`, `GASOLINE`, `CORN`, `WHEAT`, `SOYBEANS`, `SOYOIL`, `OATS`, `COFFEE`, `SUGAR`, `COCOA`, `COTTON`, `OJ`, `LUMBER`, `LCATTLE`, `FCATTLE`, `LHOGS`
- **Cryptocurrencies 24/7 (22):** `BTCUSD`, `ETHUSD`, `SOLUSD`, `XRPUSD`, `BNBUSD`, `ADAUSD`, `DOGEUSD`, `TRXUSD`, `LINKUSD`, `AVAXUSD`, `XLMUSD`, `SUIUSD`, `DOTUSD`, `LTCUSD`, `BCHUSD`, `HBARUSD`, `UNIUSD`, `NEARUSD`, `APTUSD`, `AAVEUSD`, `ATOMUSD`, `ETCUSD` (Binance batch primary with `data-api.binance.vision` mirror + Yahoo Finance history/fallback)
- **ETFs (24):** Broad US (`SPY`, `VOO`, `QQQ`, `IWM`, `VT`, `EEM`), Regional/China/Spain (`FXI`, `MCHI`, `KWEB`, `ASHR`, `EWP`), Sectors (`XLK`, `XLF`, `XLE`), Commodity/Bond (`GLD`, `SLV`, `USO`, `UNG`, `TLT`), and European UCITS (`VWCE`, `IWDA`, `CSPX`, `EQQQ`, `EXS1`)
- **Crypto ETFs & ETPs (13):** US Spot BTC/ETH/SOL/XRP/Multi (`IBIT`, `FBTC`, `ARKB`, `BITB`, `GBTC`, `ETHA`, `FETH`, `ETHE`, `BSOL`, `XRPI`, `GDLC`) + EU Xetra ETPs (`BTCE`, `ZETH`)
- **Live On-Demand Discovery:** `GET /api/v1/markets/search` queries Yahoo Finance (`/v1/finance/search`) and Binance SPOT `USDT` pairs (`/api/v3/exchangeInfo`) strictly filtered to Indices, ETFs, Commodities/Futures, and Cryptocurrencies, with lazy `1D` snapshot caching under `{prefix}/candles-ondemand/1D/`.

Supported calendar timeframes (derived dynamically from stored `1D` full history): `1D` (default), `1W`, `2W`, `1M`, `2M`, `3M`, `1Y`, `2Y`, `3Y`.

## API Endpoints

- `GET /health` & `GET /api/v1/health` — Public readiness/liveness check (`status`, `service`, `environment`, `timestamp`)
- `POST /api/v1/auth/login`, `POST /api/v1/auth/logout`, `POST /api/v1/auth/logout-all`, `GET /api/v1/auth/me`, `POST /api/v1/auth/change-password` — Session-based portal authentication (Argon2id passwords, HttpOnly `SameSite=Lax` opaque session cookie, strict `Origin`/`Referer` CSRF checks, lockout + rate limits, no email reset flow). Accounts are provisioned with `python -m app.cli.seed_user --username <name> --email <email>` and passwords are set or reset (revoking all sessions) with `python -m app.cli.set_password --username <name>`; accounts are persisted in the dedicated private `AUTH_GCS_BUCKET` (never `HISTORY_GCS_BUCKET`).

The market, strategy, and portfolio endpoints below require a valid session cookie and return `401 AUTH_REQUIRED` otherwise:

- `GET /api/v1/markets/catalog` — Static 108-instrument curated catalog metadata (`currency`, `group`, `asset_class`, `default_pinned`) with zero upstream calls
- `GET /api/v1/markets/search?q=...&limit=15` — Keyless multi-asset discovery across curated catalog, Yahoo Finance (`INDEX`, `ETF`, `FUTURE`, `CRYPTOCURRENCY`), and Binance `SPOT` `USDT` pairs
- `GET /api/v1/markets?symbols=...` — Live cached watchlist quote summary (scoped via optional `?symbols=` list or full 108-instrument batch)
- `GET /api/v1/markets/{symbol}/candles?interval=1D` — Full-history OHLCV candles (`1D`–`3Y`, GZip compressed, served from GCS/local `1D` snapshot for curated assets and lazy GCS/TTL cache for eligible on-demand tickers)
- `GET /api/v1/portfolio` & `PUT /api/v1/portfolio` — Workspace portfolio & synced watchlist persistence via CAS (account-owned: key derived server-side from the authenticated `user_id`; `If-Match` / `ETag`, stored under `{prefix}/portfolios/{sha256}.json`)
- `POST /api/v1/portfolio/import-legacy` — One-time migration of a legacy `X-Portfolio-Key` portfolio into the authenticated account (`409` if the account already has a portfolio)
- `GET /docs` — Interactive OpenAPI / Swagger UI

## Local Development & Verification

```bash
cp .env.example .env
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Populate local .data/ 1D history snapshots once (or incremental tail)
# Portfolios also persist locally under .data/{prefix}/portfolios/
HISTORY_LOCAL_DIR=.data python -m app.sync --full

# Run local server
uvicorn app.main:app --reload --port 8000

# Run lint, typecheck, and unit/API tests
ruff check .
ruff format --check .
mypy app
pytest -v

# Build container locally
docker build -t fractanomics-back:local .
```

## Trunk-Based Workflow & Google Cloud Deployment

1. **Bootstrap GCP & GitHub (one-time / after infra updates):** See [`infra/README.md`](infra/README.md) — run [`infra/bootstrap-gcp-github.ps1`](infra/bootstrap-gcp-github.ps1) (Windows PowerShell) or [`infra/bootstrap-gcp-github.sh`](infra/bootstrap-gcp-github.sh) (Linux/macOS/Git Bash) to provision the GCS `1D` history bucket, service accounts, Cloud Scheduler permissions, and GitHub variables for `fractanomics-back` and `fractanomics-front`.
2. **Feature branches -> PR to `main`:** `.github/workflows/ci.yml` (`CI`) validates linting, typing, unit tests, bootstrap dry-run scripts, and Docker build; `.github/workflows/pr-preview.yml` deploys an ephemeral `--no-traffic` tagged revision on `fractanomics-back-cert` (auto-cleaned on close).
3. **Squash-merge to `main`:** `.github/workflows/deploy-cert.yml` builds an immutable `@sha256` digest, deploys `fractanomics-back-cert` (`1Gi`), updates the `fractanomics-back-sync-cert` Cloud Run Job (`1Gi`, `900s`, `python -m app.sync`), upserts the daily `00:15 UTC` Cloud Scheduler trigger, and runs the sync job backfill.
4. **Promote to `prod`:** Trigger `.github/workflows/promote-prod.yml` via `workflow_dispatch` (gated by `prod` GitHub Environment approval) to promote the verified `cert` digest to both `fractanomics-back-prod` and `fractanomics-back-sync-prod` with zero rebuild.
5. **Automated Claude Workflows:** Interactive `@claude` assistant ([`.github/workflows/claude.yml`](.github/workflows/claude.yml)), automated PR review & auto-fix ([`.github/workflows/pr-review.yml`](.github/workflows/pr-review.yml)), and scheduled **Mon/Wed/Fri** (`06:00 UTC`) Claude Opus (Medium) security audit & remediation PRs ([`.github/workflows/security-review.yml`](.github/workflows/security-review.yml); see [`docs/security-review-workflow.md`](docs/security-review-workflow.md)).

> **Note:** Both `fractanomics-back` and `fractanomics-front` use Git **SHA-256** repositories; all workflows use `actions/checkout@v7`.

## License

[MIT](LICENSE)
