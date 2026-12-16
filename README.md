# Fractanomics Back

**Python 3.12 + FastAPI** market-data service and scheduled daily history sync job for the Fractanomics trading terminal, deployed on **Google Cloud Run** (`europe-west1`).

## 🗺️ System & Infrastructure Architecture

See [`docs/architecture.md`](docs/architecture.md) for the canonical runtime, GCS storage, Cloud Run Job + Cloud Scheduler, system inventory, feature-to-system call matrix, and CI/CD delivery diagrams.

## Core Instruments & History Depth

| Symbol | Instrument | Live Quotes | Daily (`1D`) Full-History Source | Inception |
| :--- | :--- | :--- | :--- | :--- |
| `US500` | S&P 500 Index | Yahoo (`^GSPC`) | Yahoo Finance (`^GSPC`) | **1927** |
| `US100` | Nasdaq 100 Index | Yahoo (`^NDX`) | Yahoo Finance (`^NDX`) | **1985** |
| `XAUUSD` | Gold Futures | Yahoo (`GC=F`) | Yahoo Finance (`GC=F`) | **2000** |
| `XAGUSD` | Silver Futures | Yahoo (`SI=F`) | Yahoo Finance (`SI=F`) | **2000** |
| `BTCUSD` | Bitcoin Spot | Binance (`BTCUSDT`) -> Yahoo (`BTC-USD`) | Yahoo (`BTC-USD`) + Binance (`BTCUSDT`) daily tail | **2014** |

Supported calendar timeframes (derived dynamically from stored `1D` full history): `1D` (default), `1W`, `2W`, `1M`, `2M`, `3M`, `1Y`, `2Y`, `3Y`.

## API Endpoints

- `GET /health` & `GET /api/v1/health` — Readiness/liveness check (`status`, `service`, `environment`, `timestamp`)
- `GET /api/v1/markets` — Live cached watchlist quote summary for all 5 instruments
- `GET /api/v1/markets/{symbol}/candles?interval=1D` — Full-history OHLCV candles (`1D`–`3Y`, GZip compressed, served strictly from GCS/local `1D` snapshot without upstream calls)
- `GET /api/v1/portfolio` & `PUT /api/v1/portfolio` — Workspace portfolio retrieval and CAS save (`X-Portfolio-Key` capability header + `If-Match` / `ETag`, stored under `{prefix}/portfolios/{sha256}.json`)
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
3. **Squash-merge to `main`:** `.github/workflows/deploy-cert.yml` builds an immutable `@sha256` digest, deploys `fractanomics-back-cert`, updates the `fractanomics-back-sync-cert` Cloud Run Job (`python -m app.sync`), upserts the daily `00:15 UTC` Cloud Scheduler trigger, and runs the sync job backfill.
4. **Promote to `prod`:** Trigger `.github/workflows/promote-prod.yml` via `workflow_dispatch` (gated by `prod` GitHub Environment approval) to promote the verified `cert` digest to both `fractanomics-back-prod` and `fractanomics-back-sync-prod` with zero rebuild.

> **Note:** Both `fractanomics-back` and `fractanomics-front` use Git **SHA-256** repositories; all workflows use `actions/checkout@v7`.

## License

[MIT](LICENSE)
