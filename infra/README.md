# Fractanomics GCP & GitHub Infrastructure Runbook

[`bootstrap-gcp-github.ps1`](bootstrap-gcp-github.ps1) (Windows PowerShell) and [`bootstrap-gcp-github.sh`](bootstrap-gcp-github.sh) (Linux / macOS / Git Bash) are equivalent idempotent provisioning scripts covering both **`fractanomics-back`** and **`fractanomics-front`**.

## Prerequisites

1. A Google Cloud project with **Billing enabled** (create or choose one in Google Cloud Console).
2. Local CLIs authenticated with admin permissions (no `jq` required):
   - `gcloud auth login`
   - `gh auth status` (with `admin` permissions on `AntaresAndBharani/fractanomics-back` and `AntaresAndBharani/fractanomics-front`)

## 1. Run Bootstrap

### Option A — Windows PowerShell (5.1 or 7+)

Preview commands without making changes:

```powershell
.\infra\bootstrap-gcp-github.ps1 `
  -Project <YOUR_GCP_PROJECT_ID> `
  -ProdReviewer <YOUR_GITHUB_USERNAME> `
  -DryRun
```

Apply GCP + GitHub setup:

```powershell
.\infra\bootstrap-gcp-github.ps1 `
  -Project <YOUR_GCP_PROJECT_ID> `
  -ProdReviewer <YOUR_GITHUB_USERNAME>
```

### Option B — Linux / macOS / Git Bash

Preview commands without making changes:

```bash
./infra/bootstrap-gcp-github.sh \
  --project <YOUR_GCP_PROJECT_ID> \
  --prod-reviewer <YOUR_GITHUB_USERNAME> \
  --dry-run
```

Apply GCP + GitHub setup:

```bash
./infra/bootstrap-gcp-github.sh \
  --project <YOUR_GCP_PROJECT_ID> \
  --prod-reviewer <YOUR_GITHUB_USERNAME>
```

### What Gets Provisioned

- **GCP (`europe-west1` by default — Tier-1 free tier & Binance/Yahoo compatible):**
  - Enables `run`, `artifactregistry`, `storage`, `cloudscheduler`, `iam`, `iamcredentials`, and `cloudresourcemanager` APIs.
  - Creates Artifact Registry Docker repo `fractanomics` with automatic 14-day cleanup of untagged images and `pr-*` tags (keeping the 10 most recent versions).
  - Creates GCS bucket `fractanomics-market-data-<project>` (`--uniform-bucket-level-access --public-access-prevention`) with a 14-day delete lifecycle rule on `pr-previews/`, storing compressed `1D` full-history snapshots (`cert/candles/1D/*.json.gz`, `prod/candles/1D/*.json.gz`) and SHA-256 keyed workspace portfolios (`cert/portfolios/*.json`, `prod/portfolios/*.json`, `pr-previews/pr-*/portfolios/*.json`).
  - Creates three least-privilege service accounts:
    - `fractanomics-deployer@<PROJECT>.iam.gserviceaccount.com` (`roles/run.admin`, `roles/artifactregistry.writer`, `roles/iam.serviceAccountUser`, `roles/cloudscheduler.admin`).
    - `fractanomics-back-runtime@<PROJECT>.iam.gserviceaccount.com` (`roles/storage.objectViewer` bucket-wide for candles + conditional `roles/storage.objectUser` restricted to `cert/portfolios/`, `prod/portfolios/`, and `pr-previews/`).
    - `fractanomics-sync-runner@<PROJECT>.iam.gserviceaccount.com` (`roles/storage.objectUser` on the history bucket + `roles/run.invoker` for Cloud Run Job & `00:15 UTC` Cloud Scheduler triggers).
  - Creates Workload Identity Pool `github-actions` + OIDC Provider `github-oidc` restricted via CEL attribute condition exclusively to `AntaresAndBharani/fractanomics-back` and `AntaresAndBharani/fractanomics-front`.
- **GitHub (both repos):**
  - Enforces squash-only merges and automatic deletion of merged head branches.
  - Creates `cert` and `prod` environments restricted via branch policies to `main` (`prod` requires approval from `--prod-reviewer` / `-ProdReviewer` when specified).
  - Configures shared repository variables (`GCP_PROJECT_ID`, `GCP_REGION`, `ARTIFACT_REGISTRY_REPO`, `WIF_PROVIDER`, `WIF_SERVICE_ACCOUNT`) and backend-only variables (`HISTORY_GCS_BUCKET`, `BACK_RUNTIME_SERVICE_ACCOUNT`, `SYNC_RUNNER_SERVICE_ACCOUNT`).
  - Creates solo-friendly `main` branch ruleset (`fractanomics-trunk-main`): blocks direct pushes/deletions/force-pushes and requires green `CI` checks on Pull Requests.

## 2. First `cert` Deployment Order

> **Deploy backend first, then frontend.**

1. Run (or merge to trigger) **`Deploy Cert`** in **`fractanomics-back`**:
   - Deploys Cloud Run service `fractanomics-back-cert` (`--allow-unauthenticated`, `--min-instances=0`) and verifies `/health` & `/api/v1/health`.
   - Deploys Cloud Run Job `fractanomics-back-sync-cert` (`python -m app.sync`) using the exact same immutable image, upserts daily `00:15 UTC` Cloud Scheduler job `fractanomics-sync-cert-daily`, and runs initial backfill into `gs://<HISTORY_GCS_BUCKET>/cert/candles/1D/*.json.gz`.
   - CLI shortcut: `gh workflow run deploy-cert.yml -R AntaresAndBharani/fractanomics-back`
2. Run (or merge to trigger) **`Deploy Cert`** in **`fractanomics-front`**:
   - Resolves `fractanomics-back-cert`'s live URL via `gcloud run services describe` and deploys `fractanomics-front-cert` with `BACKEND_URL` injected into Nginx at container startup.
   - Smoke-tests `/health` and `/api/v1/health` end-to-end.
   - CLI shortcut: `gh workflow run deploy-cert.yml -R AntaresAndBharani/fractanomics-front`

## 3. Ephemeral PR Previews & `prod` Promotion

- **PR Previews:** Once `*-cert` exists, subsequent same-repo PRs automatically deploy a zero-traffic Cloud Run tagged revision (`--tag pr-<number>`) and comment the live HTTPS preview URL on the PR, then remove the tag when the PR closes.
- **Production Promotion:** Run `.github/workflows/promote-prod.yml` (`Promote Prod`) via `workflow_dispatch` first in `fractanomics-back`, then in `fractanomics-front`. After you approve the `prod` GitHub Environment gate, the exact verified `cert` image digest is promoted with zero rebuild (updating `fractanomics-back-prod`, `fractanomics-back-sync-prod`, and `fractanomics-sync-prod-daily` at `00:15 UTC`).

## 4. Auth & User Setup (CLI-Only Passwords)

Portal authentication uses username/password with HttpOnly session cookies backed by the private `fractanomics-auth-<project>` GCS bucket. There is no external email service or Secret Manager dependency — passwords are set and reset strictly via operator CLI.

1. Run the bootstrap script (creates `fractanomics-auth-<project>` and sets `AUTH_GCS_BUCKET`).
2. Deploy (`deploy-cert.yml`, then `promote-prod.yml`). Frontend origins are auto-discovered at deploy time (optional overrides: repo vars `APP_PUBLIC_BASE_URL`, `CORS_ORIGINS`).
3. Create a user with an initial password (masked interactive prompt, requires Python 3.12+):
   ```powershell
   $env:AUTH_GCS_BUCKET = "fractanomics-auth-<project>"
   $env:AUTH_GCS_PREFIX = "cert"
   $env:GCS_ACCESS_TOKEN = (gcloud auth print-access-token)
   python -m app.cli.seed_user --username <username> --email <email>
   ```
4. Reset an existing user's password (also unlocks account and revokes all active sessions):
   ```powershell
   python -m app.cli.set_password --username <username_or_email>
   ```
   *(For scripted use, pass `--password-stdin` and pipe a single line on stdin — never pass plaintext passwords as CLI arguments.)*

