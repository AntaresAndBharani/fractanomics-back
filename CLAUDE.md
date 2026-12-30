# CLAUDE.md — Fractanomics Backend

Python 3.12 / FastAPI service (`AntaresAndBharani/fractanomics-back`) serving market candles and authenticated user portfolios from GCS-backed stores. Deployed on Cloud Run (cert -> prod digest promotion).

## Commands
- Install: `pip install -e ".[dev]"`
- Lint/format: `ruff check .` and `ruff format --check .` (line length 100; rules `E,F,I,B,UP`)
- Types: `mypy app` (strict)
- Tests: `pytest -v` (`tests/`)
- Vendored plugin integrity: `python3 .github/workflows/scripts/sync_claude_plugins.py --check`

## Layout
- `app/main.py` routes; `app/models.py` Pydantic models; `app/config.py` settings
- `app/auth/` session auth helpers (Argon2id, mailer); `app/services/` business logic; `app/storage/` local/GCS stores; `app/providers/` Yahoo/Binance clients; `app/sync.py` + `app/precompute_entries.py` + `app/cli/` jobs (Cloud Run Jobs: `fractanomics-back-sync-*`, `fractanomics-back-entries-*`)
- `infra/` GCP/GitHub bootstrap scripts; `docs/architecture.md` canonical architecture
- `.github/workflows/` CI, previews, deploys, Claude workflows; `.claude/plugins/` vendored plugin marketplace (never hand-edit)

## Invariants
- GCS prefix isolation: `cert/*`, `prod/*`, `pr-previews/pr-N`; market data in `HISTORY_GCS_BUCKET`, auth data in the private `AUTH_GCS_BUCKET`.
- Session auth: Argon2id hashes, HttpOnly session cookie, CSRF protection on state-changing routes; legacy `X-Portfolio-Key` is import-only.
- Repo uses Git `sha256` objects: workflows must use `actions/checkout@v7`, `actions/setup-python@v7`, `actions/setup-node@v7`.
- Never put `${{ inputs.* }}` / `${{ github.event.* }}` directly in `run:` blocks; pass them via `env:`.
- Update `docs/architecture.md` whenever systems, storage, secrets, entry points or workflows change; PRs declare `Architecture Impact:`.
- Never commit secrets (names only in docs), `.env`, or temp artifacts (`pr_meta.json`, `pr_diff.txt`, `pr_review_output.json`, `security_review_output.json`).
- Keep files UTF-8 without BOM, LF endings.

## Claude automation
`claude.yml` (@claude), `pr-review.yml` (review, auto-fix, auto-merge), `security-review.yml` (scheduled audit) and `update-claude-plugins.yml` (weekly vendored plugin sync) load plugins from `./.claude/plugins`. Security hints for the `security-guidance` plugin are in `.claude/claude-security-guidance.md`.
