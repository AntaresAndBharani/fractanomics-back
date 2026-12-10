# Fractanomics Back

Stateless **Python 3.12 + FastAPI** market-data service for the Fractanomics trading terminal, deployed on **Google Cloud Run** (`europe-west1`).

## 🗺️ System & Infrastructure Architecture

See [`docs/architecture.md`](docs/architecture.md) for the canonical runtime, cloud infrastructure, system inventory, feature-to-system call matrix, and CI/CD delivery diagrams.

## Core Instruments & Feeds

| Symbol | Instrument | Primary Provider | Upstream Ticker | Fallback |
| :--- | :--- | :--- | :--- | :--- |
| `US500` | S&P 500 E-Mini Futures | Yahoo Finance | `ES=F` | — |
| `US100` | Nasdaq 100 E-Mini Futures | Yahoo Finance | `NQ=F` | — |
| `XAUUSD` | Gold Futures | Yahoo Finance | `GC=F` | — |
| `XAGUSD` | Silver Futures | Yahoo Finance | `SI=F` | — |
| `BTCUSD` | Bitcoin Spot | Binance | `BTCUSDT` | Yahoo Finance (`BTC-USD`) |

Supported candle intervals: `15m`, `1H`, `4H` (UTC-aligned from `60m` for Yahoo feeds), `1D`, `1W`.

## API Endpoints

- `GET /health` & `GET /api/v1/health` — Readiness/liveness check (`status`, `service`, `environment`, `timestamp`)
- `GET /api/v1/markets` — Cached watchlist quote summary for all 5 instruments
- `GET /api/v1/markets/{symbol}/candles?interval=1H` — Normalized OHLCV candles + staleness metadata
- `GET /docs` — Interactive OpenAPI / Swagger UI

## Local Development & Verification

```bash
cp .env.example .env
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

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

1. **Bootstrap GCP & GitHub (one-time):** See [`infra/README.md`](infra/README.md) — run [`infra/bootstrap-gcp-github.ps1`](infra/bootstrap-gcp-github.ps1) (Windows PowerShell) or [`infra/bootstrap-gcp-github.sh`](infra/bootstrap-gcp-github.sh) (Linux/macOS/Git Bash) to provision both `fractanomics-back` and `fractanomics-front` without needing `jq`.
2. **Feature branches -> PR to `main`:** `.github/workflows/ci.yml` (`CI`) validates linting, typing, unit tests, and Docker build; `.github/workflows/pr-preview.yml` deploys an ephemeral `--no-traffic` tagged revision on `fractanomics-back-cert` (auto-cleaned on close).
3. **Squash-merge to `main`:** `.github/workflows/deploy-cert.yml` builds an immutable `@sha256` digest, deploys `fractanomics-back-cert`, and smoke-tests `/health`.
4. **Promote to `prod`:** Trigger `.github/workflows/promote-prod.yml` via `workflow_dispatch` (gated by `prod` GitHub Environment approval) to promote the verified `cert` digest with zero rebuild.

> **Note:** Both `fractanomics-back` and `fractanomics-front` use Git **SHA-256** repositories; all workflows use `actions/checkout@v7`.

## License

[MIT](LICENSE)
