# Fractanomics GCP & GitHub Infrastructure Runbook

[`bootstrap-gcp-github.sh`](bootstrap-gcp-github.sh) is the shared idempotent provisioning script for both **`fractanomics-back`** and **`fractanomics-front`**.

## Prerequisites

1. A Google Cloud project with **Billing enabled** (create or choose one in Google Cloud Console).
2. Local CLIs authenticated with admin permissions:
   - `gcloud auth login`
   - `gh auth status` (with `admin` permissions on `AntaresAndBharani/fractanomics-back` and `AntaresAndBharani/fractanomics-front`)
   - `jq` installed on `PATH`

## 1. Run Bootstrap

Preview the commands without making changes:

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
  - Enables `run`, `artifactregistry`, `iam`, `iamcredentials`, and `cloudresourcemanager` APIs.
  - Creates Artifact Registry Docker repo `fractanomics` with automatic 14-day cleanup of untagged images and `pr-*` tags (keeping the 10 most recent versions).
  - Creates service account `fractanomics-deployer@<PROJECT>.iam.gserviceaccount.com` with `roles/run.admin`, `roles/artifactregistry.writer`, and `roles/iam.serviceAccountUser`.
  - Creates Workload Identity Pool `github-actions` + OIDC Provider `github-oidc` restricted via CEL attribute condition exclusively to `AntaresAndBharani/fractanomics-back` and `AntaresAndBharani/fractanomics-front`.
- **GitHub (both repos):**
  - Enforces squash-only merges and automatic deletion of merged head branches.
  - Creates protected `cert` and `prod` environments (`prod` requires approval from `--prod-reviewer` when specified).
  - Configures repository variables (`GCP_PROJECT_ID`, `GCP_REGION`, `ARTIFACT_REGISTRY_REPO`, `WIF_PROVIDER`, `WIF_SERVICE_ACCOUNT`).
  - Creates solo-friendly `main` branch ruleset (`fractanomics-trunk-main`): blocks direct pushes/deletions/force-pushes and requires green `CI` checks on Pull Requests.

## 2. First `cert` Deployment Order

> **Deploy backend first, then frontend.**

1. Merge (or trigger `Deploy Cert` on) **`fractanomics-back`** `main`.
   - Deploys Cloud Run service `fractanomics-back-cert` (`--allow-unauthenticated`, `--min-instances=0`) and verifies `/health`.
2. Merge (or trigger `Deploy Cert` on) **`fractanomics-front`** `main`.
   - Resolves `fractanomics-back-cert`'s live URL via `gcloud run services describe` and deploys `fractanomics-front-cert` with `BACKEND_URL` injected into Nginx at container startup.
   - Smoke-tests `/healthz` and `/api/v1/health` end-to-end.

## 3. Ephemeral PR Previews & `prod` Promotion

- **PR Previews:** Once `*-cert` exists, subsequent same-repo PRs automatically deploy a zero-traffic Cloud Run tagged revision (`--tag pr-<number>`) and comment the live HTTPS preview URL on the PR, then remove the tag when the PR closes.
- **Production Promotion:** Run `.github/workflows/promote-prod.yml` (`Promote Prod`) via `workflow_dispatch` first in `fractanomics-back`, then in `fractanomics-front`. After you approve the `prod` GitHub Environment gate, the exact verified `cert` image digest is promoted with zero rebuild.
