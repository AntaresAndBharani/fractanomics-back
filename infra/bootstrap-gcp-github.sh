#!/usr/bin/env bash
set -euo pipefail

# Idempotent bootstrap script for Fractanomics (fractanomics-back + fractanomics-front).
# Provisions GCP (APIs, Artifact Registry, GCS 1D History Bucket, Service Accounts, Cloud Scheduler role,
# Keyless GitHub OIDC WIF) and GitHub (squash-only trunk settings, cert/prod environments, repo vars,
# main ruleset). Requires only: gcloud (for GCP) and gh (for GitHub). No jq dependency.

ORG="AntaresAndBharani"
GCP_PROJECT_ID="${GCP_PROJECT_ID:-}"
GCP_REGION="europe-west1"
AR_REPO="fractanomics"
HISTORY_BUCKET="${HISTORY_GCS_BUCKET:-}"
POOL_ID="github-actions"
PROVIDER_ID="github-oidc"
SA_NAME="fractanomics-deployer"
RUNTIME_SA_NAME="fractanomics-back-runtime"
SYNC_SA_NAME="fractanomics-sync-runner"
PROD_REVIEWER=""
GCP_ONLY=false
GITHUB_ONLY=false
DRY_RUN=false

REPOS=("fractanomics-back" "fractanomics-front")

usage() {
  cat <<'EOF'
Usage: infra/bootstrap-gcp-github.sh [OPTIONS]

Provision GCP Cloud Run / Artifact Registry / GCS History Bucket / WIF OIDC and
GitHub Environments / Variables / Trunk Rulesets for fractanomics-back and fractanomics-front.

Options:
  --project <id>           GCP Project ID (required unless --github-only)
  --region <region>        GCP region (default: europe-west1)
  --org <org>              GitHub organization/owner (default: AntaresAndBharani)
  --ar-repo <name>         Artifact Registry Docker repository (default: fractanomics)
  --history-bucket <name>  GCS bucket for 1D history snapshots (default: fractanomics-market-data-<project>)
  --prod-reviewer <user>   GitHub username to require as prod environment reviewer
  --gcp-only               Only provision GCP resources (skip GitHub setup)
  --github-only            Only configure GitHub repo settings/environments/rulesets
  --dry-run                Print planned commands without modifying GCP or GitHub
  -h, --help               Show this help message
EOF
}

require_value() {
  if [[ $# -lt 2 || -z "${2:-}" ]]; then
    echo "Error: option '$1' requires a non-empty value." >&2
    usage >&2
    exit 1
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)
      require_value "$@"
      GCP_PROJECT_ID="$2"
      shift 2
      ;;
    --region)
      require_value "$@"
      GCP_REGION="$2"
      shift 2
      ;;
    --org)
      require_value "$@"
      ORG="$2"
      shift 2
      ;;
    --ar-repo)
      require_value "$@"
      AR_REPO="$2"
      shift 2
      ;;
    --history-bucket)
      require_value "$@"
      HISTORY_BUCKET="$2"
      shift 2
      ;;
    --prod-reviewer)
      require_value "$@"
      PROD_REVIEWER="$2"
      shift 2
      ;;
    --gcp-only)
      GCP_ONLY=true
      shift
      ;;
    --github-only)
      GITHUB_ONLY=true
      shift
      ;;
    --dry-run)
      DRY_RUN=true
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ "$GCP_ONLY" == true && "$GITHUB_ONLY" == true ]]; then
  echo "Error: --gcp-only and --github-only cannot be combined." >&2
  exit 1
fi

if [[ "$GITHUB_ONLY" == false && -z "$GCP_PROJECT_ID" ]]; then
  echo "Error: --project <GCP_PROJECT_ID> is required unless --github-only is set." >&2
  exit 1
fi

if ! [[ "$ORG" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "Error: invalid GitHub org/owner '${ORG}'." >&2
  exit 1
fi

if [[ -n "$GCP_PROJECT_ID" ]] && ! [[ "$GCP_PROJECT_ID" =~ ^[A-Za-z0-9][A-Za-z0-9.:_-]*$ ]]; then
  echo "Error: invalid GCP project ID '${GCP_PROJECT_ID}'." >&2
  exit 1
fi

if [[ -z "$HISTORY_BUCKET" && -n "$GCP_PROJECT_ID" ]]; then
  SAFE_PROJ="$(printf '%s' "$GCP_PROJECT_ID" | tr '[:upper:]:' '[:lower:]-')"
  HISTORY_BUCKET="fractanomics-market-data-${SAFE_PROJ}"
fi

if [[ -n "$HISTORY_BUCKET" ]] && ! [[ "$HISTORY_BUCKET" =~ ^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$ ]]; then
  echo "Error: invalid GCS bucket name '${HISTORY_BUCKET}'." >&2
  exit 1
fi

AUTH_BUCKET="${AUTH_GCS_BUCKET:-}"
if [[ -z "$AUTH_BUCKET" && -n "$GCP_PROJECT_ID" ]]; then
  SAFE_PROJ="$(printf '%s' "$GCP_PROJECT_ID" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9-]/-/g')"
  AUTH_BUCKET="fractanomics-auth-${SAFE_PROJ}"
fi
if [[ -n "$AUTH_BUCKET" ]] && ! [[ "$AUTH_BUCKET" =~ ^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$ ]]; then
  echo "Error: invalid auth GCS bucket name '${AUTH_BUCKET}'." >&2
  exit 1
fi

# Support Windows Cloud SDK inside Git Bash when only gcloud.cmd is on PATH
if ! command -v gcloud >/dev/null 2>&1 && command -v gcloud.cmd >/dev/null 2>&1; then
  gcloud() {
    gcloud.cmd "$@"
  }
fi

native_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$1"
  else
    printf '%s' "$1"
  fi
}

run() {
  if [[ "$DRY_RUN" == true ]]; then
    printf '[dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "Error: required CLI '$1' is not installed or not on PATH." >&2
    exit 1
  fi
}

if [[ "$DRY_RUN" == false ]]; then
  if [[ "$GITHUB_ONLY" == false ]]; then
    if ! command -v gcloud >/dev/null 2>&1 && ! command -v gcloud.cmd >/dev/null 2>&1; then
      echo "Error: required CLI 'gcloud' is not installed or not on PATH." >&2
      exit 1
    fi
  fi
  if [[ "$GCP_ONLY" == false ]]; then
    require_cmd gh
  fi
fi

POLICY_FILE=""
LIFECYCLE_FILE=""
PORTFOLIO_IAM_FLAGS_FILE=""
WIF_FLAGS_FILE=""
cleanup() {
  rm -f "${POLICY_FILE}" "${LIFECYCLE_FILE}" "${PORTFOLIO_IAM_FLAGS_FILE}" "${WIF_FLAGS_FILE}"
}
trap cleanup EXIT

WIF_PROVIDER_FULL=""
SA_EMAIL=""
RUNTIME_SA_EMAIL=""
SYNC_SA_EMAIL=""

if [[ "$GITHUB_ONLY" == false ]]; then
  SA_EMAIL="${SA_NAME}@${GCP_PROJECT_ID}.iam.gserviceaccount.com"
  RUNTIME_SA_EMAIL="${RUNTIME_SA_NAME}@${GCP_PROJECT_ID}.iam.gserviceaccount.com"
  SYNC_SA_EMAIL="${SYNC_SA_NAME}@${GCP_PROJECT_ID}.iam.gserviceaccount.com"

  echo "==> [GCP] Enabling required APIs on project '${GCP_PROJECT_ID}'..."
  run gcloud services enable \
    run.googleapis.com \
    artifactregistry.googleapis.com \
    storage.googleapis.com \
    cloudscheduler.googleapis.com \
    secretmanager.googleapis.com \
    iam.googleapis.com \
    iamcredentials.googleapis.com \
    cloudresourcemanager.googleapis.com \
    --project="$GCP_PROJECT_ID"

  if [[ "$DRY_RUN" == true ]]; then
    GCP_PROJECT_NUMBER="000000000000"
  else
    GCP_PROJECT_NUMBER="$(gcloud projects describe "$GCP_PROJECT_ID" --format='value(projectNumber)' | tr -d '\r')"
    if ! [[ "$GCP_PROJECT_NUMBER" =~ ^[0-9]+$ ]]; then
      echo "Error: could not resolve numeric projectNumber for GCP project '${GCP_PROJECT_ID}'." >&2
      exit 1
    fi
  fi

  echo "==> [GCP] Ensuring Artifact Registry repository '${AR_REPO}' in '${GCP_REGION}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud artifacts repositories describe "$AR_REPO" \
    --location="$GCP_REGION" --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    run gcloud artifacts repositories create "$AR_REPO" \
      --repository-format=docker \
      --location="$GCP_REGION" \
      --description="Fractanomics container images" \
      --project="$GCP_PROJECT_ID"
  else
    echo "    Artifact Registry repo '${AR_REPO}' already exists."
  fi

  POLICY_FILE="$(mktemp)"
  cat >"$POLICY_FILE" <<'JSON'
[
  {
    "name": "delete-untagged-14d",
    "action": {"type": "Delete"},
    "condition": {"tagState": "untagged", "olderThan": "14d"}
  },
  {
    "name": "delete-pr-previews-14d",
    "action": {"type": "Delete"},
    "condition": {"tagState": "tagged", "tagPrefixes": ["pr-"], "olderThan": "14d"}
  },
  {
    "name": "keep-recent-10",
    "action": {"type": "Keep"},
    "mostRecentVersions": {"keepCount": 10}
  }
]
JSON
  POLICY_PATH="$(native_path "$POLICY_FILE")"

  echo "==> [GCP] Applying Artifact Registry cleanup policy..."
  run gcloud artifacts repositories set-cleanup-policies "$AR_REPO" \
    --location="$GCP_REGION" \
    --policy="$POLICY_PATH" \
    --no-dry-run \
    --project="$GCP_PROJECT_ID"

  echo "==> [GCP] Ensuring GCS 1D history & portfolio bucket 'gs://${HISTORY_BUCKET}' in '${GCP_REGION}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud storage buckets describe "gs://${HISTORY_BUCKET}" \
    --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    run gcloud storage buckets create "gs://${HISTORY_BUCKET}" \
      --location="$GCP_REGION" \
      --uniform-bucket-level-access \
      --public-access-prevention \
      --project="$GCP_PROJECT_ID"
  else
    echo "    GCS bucket 'gs://${HISTORY_BUCKET}' already exists."
  fi

  LIFECYCLE_FILE="$(mktemp)"
  cat >"$LIFECYCLE_FILE" <<'JSON'
{
  "lifecycle": {
    "rule": [
      {
        "action": { "type": "Delete" },
        "condition": {
          "age": 14,
          "matchesPrefix": ["pr-previews/"]
        }
      },
      {
        "action": { "type": "Delete" },
        "condition": {
          "age": 30,
          "matchesPrefix": ["cert/candles-ondemand/", "prod/candles-ondemand/"]
        }
      }
    ]
  }
}
JSON
  LIFECYCLE_PATH="$(native_path "$LIFECYCLE_FILE")"
  echo "==> [GCP] Applying 14-day pr-previews/ and 30-day candles-ondemand/ lifecycle rules to 'gs://${HISTORY_BUCKET}'..."
  run gcloud storage buckets update "gs://${HISTORY_BUCKET}" \
    --lifecycle-file="$LIFECYCLE_PATH" \
    --project="$GCP_PROJECT_ID"

  echo "==> [GCP] Ensuring deployer service account '${SA_EMAIL}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud iam service-accounts describe "$SA_EMAIL" \
    --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    run gcloud iam service-accounts create "$SA_NAME" \
      --display-name="Fractanomics GitHub Actions Deployer" \
      --project="$GCP_PROJECT_ID"
  else
    echo "    Service account '${SA_EMAIL}' already exists."
  fi

  for ROLE in roles/run.admin roles/artifactregistry.writer roles/iam.serviceAccountUser roles/cloudscheduler.admin; do
    echo "    Granting ${ROLE} to ${SA_EMAIL}..."
    run gcloud projects add-iam-policy-binding "$GCP_PROJECT_ID" \
      --member="serviceAccount:${SA_EMAIL}" \
      --role="$ROLE" \
      --condition=None \
      --quiet >/dev/null
  done

  echo "==> [GCP] Ensuring backend runtime service account '${RUNTIME_SA_EMAIL}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud iam service-accounts describe "$RUNTIME_SA_EMAIL" \
    --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    run gcloud iam service-accounts create "$RUNTIME_SA_NAME" \
      --display-name="Fractanomics Backend Runtime" \
      --project="$GCP_PROJECT_ID"
  else
    echo "    Service account '${RUNTIME_SA_EMAIL}' already exists."
  fi
  echo "    Granting roles/storage.objectViewer on gs://${HISTORY_BUCKET} to ${RUNTIME_SA_EMAIL}..."
  run gcloud storage buckets add-iam-policy-binding "gs://${HISTORY_BUCKET}" \
    --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
    --role="roles/storage.objectViewer" \
    --condition=None \
    --project="$GCP_PROJECT_ID" >/dev/null

  PORTFOLIO_PREFIX_COND="resource.name.startsWith('projects/_/buckets/${HISTORY_BUCKET}/objects/cert/portfolios/') || resource.name.startsWith('projects/_/buckets/${HISTORY_BUCKET}/objects/prod/portfolios/') || resource.name.startsWith('projects/_/buckets/${HISTORY_BUCKET}/objects/cert/candles-ondemand/') || resource.name.startsWith('projects/_/buckets/${HISTORY_BUCKET}/objects/prod/candles-ondemand/') || resource.name.startsWith('projects/_/buckets/${HISTORY_BUCKET}/objects/pr-previews/')"
  PORTFOLIO_IAM_FLAGS_FILE="$(mktemp)"
  cat >"$PORTFOLIO_IAM_FLAGS_FILE" <<JSON
{
  "--member": "serviceAccount:${RUNTIME_SA_EMAIL}",
  "--role": "roles/storage.objectUser",
  "--condition": "expression=${PORTFOLIO_PREFIX_COND},title=fractanomics_portfolio_prefixes",
  "--project": "${GCP_PROJECT_ID}"
}
JSON
  PORTFOLIO_IAM_FLAGS_PATH="$(native_path "$PORTFOLIO_IAM_FLAGS_FILE")"
  echo "    Granting conditional roles/storage.objectUser on portfolio and on-demand prefixes to ${RUNTIME_SA_EMAIL}..."
  run gcloud storage buckets add-iam-policy-binding "gs://${HISTORY_BUCKET}" \
    --flags-file="$PORTFOLIO_IAM_FLAGS_PATH" >/dev/null

  echo "==> [GCP] Ensuring dedicated private auth GCS bucket 'gs://${AUTH_BUCKET}' in '${GCP_REGION}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud storage buckets describe "gs://${AUTH_BUCKET}" \
    --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    run gcloud storage buckets create "gs://${AUTH_BUCKET}" \
      --location="$GCP_REGION" \
      --uniform-bucket-level-access \
      --public-access-prevention \
      --project="$GCP_PROJECT_ID"
  else
    echo "    GCS bucket 'gs://${AUTH_BUCKET}' already exists."
  fi
  echo "    Granting roles/storage.objectUser on gs://${AUTH_BUCKET} strictly to ${RUNTIME_SA_EMAIL}..."
  run gcloud storage buckets add-iam-policy-binding "gs://${AUTH_BUCKET}" \
    --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
    --role="roles/storage.objectUser" \
    --condition=None \
    --project="$GCP_PROJECT_ID" >/dev/null

  echo "==> [GCP] Ensuring Secret Manager placeholders for transactional email credentials..."
  for SECRET_NAME in resend-api-key auth-email-from; do
    if [[ "$DRY_RUN" == true ]] || ! gcloud secrets describe "$SECRET_NAME" \
      --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
      run gcloud secrets create "$SECRET_NAME" \
        --replication-policy="automatic" \
        --project="$GCP_PROJECT_ID"
    fi
    run gcloud secrets add-iam-policy-binding "$SECRET_NAME" \
      --member="serviceAccount:${RUNTIME_SA_EMAIL}" \
      --role="roles/secretmanager.secretAccessor" \
      --project="$GCP_PROJECT_ID" >/dev/null
  done

  echo "==> [GCP] Ensuring daily history sync service account '${SYNC_SA_EMAIL}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud iam service-accounts describe "$SYNC_SA_EMAIL" \
    --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    run gcloud iam service-accounts create "$SYNC_SA_NAME" \
      --display-name="Fractanomics Daily History Sync Runner" \
      --project="$GCP_PROJECT_ID"
  else
    echo "    Service account '${SYNC_SA_EMAIL}' already exists."
  fi
  echo "    Granting roles/storage.objectUser on gs://${HISTORY_BUCKET} to ${SYNC_SA_EMAIL}..."
  run gcloud storage buckets add-iam-policy-binding "gs://${HISTORY_BUCKET}" \
    --member="serviceAccount:${SYNC_SA_EMAIL}" \
    --role="roles/storage.objectUser" \
    --condition=None \
    --project="$GCP_PROJECT_ID" >/dev/null
  echo "    Granting roles/run.invoker to ${SYNC_SA_EMAIL}..."
  run gcloud projects add-iam-policy-binding "$GCP_PROJECT_ID" \
    --member="serviceAccount:${SYNC_SA_EMAIL}" \
    --role="roles/run.invoker" \
    --condition=None \
    --quiet >/dev/null

  echo "==> [GCP] Ensuring Workload Identity Pool '${POOL_ID}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud iam workload-identity-pools describe "$POOL_ID" \
    --location="global" --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    run gcloud iam workload-identity-pools create "$POOL_ID" \
      --location="global" \
      --display-name="GitHub Actions OIDC Pool" \
      --project="$GCP_PROJECT_ID"
  else
    echo "    Workload Identity Pool '${POOL_ID}' already exists."
  fi

  ATTR_COND="attribute.repository == '${ORG}/fractanomics-back' || attribute.repository == '${ORG}/fractanomics-front'"
  WIF_FLAGS_FILE="$(mktemp)"
  WIF_FLAGS_PATH="$(native_path "$WIF_FLAGS_FILE")"

  echo "==> [GCP] Ensuring OIDC Provider '${PROVIDER_ID}'..."
  if [[ "$DRY_RUN" == true ]] || ! gcloud iam workload-identity-pools providers describe "$PROVIDER_ID" \
    --workload-identity-pool="$POOL_ID" --location="global" --project="$GCP_PROJECT_ID" >/dev/null 2>&1; then
    cat >"$WIF_FLAGS_FILE" <<JSON
{
  "--location": "global",
  "--workload-identity-pool": "${POOL_ID}",
  "--display-name": "GitHub Actions OIDC",
  "--issuer-uri": "https://token.actions.githubusercontent.com",
  "--attribute-mapping": {
    "google.subject": "assertion.sub",
    "attribute.actor": "assertion.actor",
    "attribute.repository": "assertion.repository",
    "attribute.repository_owner": "assertion.repository_owner"
  },
  "--attribute-condition": "${ATTR_COND}",
  "--project": "${GCP_PROJECT_ID}"
}
JSON
    run gcloud iam workload-identity-pools providers create-oidc "$PROVIDER_ID" \
      --flags-file="$WIF_FLAGS_PATH"
  else
    cat >"$WIF_FLAGS_FILE" <<JSON
{
  "--location": "global",
  "--workload-identity-pool": "${POOL_ID}",
  "--attribute-mapping": {
    "google.subject": "assertion.sub",
    "attribute.actor": "assertion.actor",
    "attribute.repository": "assertion.repository",
    "attribute.repository_owner": "assertion.repository_owner"
  },
  "--attribute-condition": "${ATTR_COND}",
  "--project": "${GCP_PROJECT_ID}"
}
JSON
    run gcloud iam workload-identity-pools providers update-oidc "$PROVIDER_ID" \
      --flags-file="$WIF_FLAGS_PATH"
  fi

  WIF_PROVIDER_FULL="projects/${GCP_PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/providers/${PROVIDER_ID}"

  for REPO in "${REPOS[@]}"; do
    echo "    Binding Workload Identity User for ${ORG}/${REPO}..."
    run gcloud iam service-accounts add-iam-policy-binding "$SA_EMAIL" \
      --project="$GCP_PROJECT_ID" \
      --role="roles/iam.workloadIdentityUser" \
      --member="principalSet://iam.googleapis.com/projects/${GCP_PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/attribute.repository/${ORG}/${REPO}" \
      --condition=None \
      --quiet >/dev/null
  done
fi

if [[ "$GCP_ONLY" == false ]]; then
  PROD_ENV_PAYLOAD='{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'
  if [[ -n "$PROD_REVIEWER" ]]; then
    if [[ "$DRY_RUN" == true ]]; then
      REVIEWER_ID="123456"
    else
      REVIEWER_ID="$(gh api "users/${PROD_REVIEWER}" --jq '.id' | tr -d '\r')"
      if ! [[ "$REVIEWER_ID" =~ ^[0-9]+$ ]]; then
        echo "Error: could not resolve numeric GitHub ID for reviewer '${PROD_REVIEWER}'." >&2
        exit 1
      fi
    fi
    PROD_ENV_PAYLOAD="{\"wait_timer\":0,\"reviewers\":[{\"type\":\"User\",\"id\":${REVIEWER_ID}}],\"deployment_branch_policy\":{\"protected_branches\":false,\"custom_branch_policies\":true}}"
  fi

  read -r -d '' RULESET_PAYLOAD <<'JSON' || true
{
  "name": "fractanomics-trunk-main",
  "target": "branch",
  "enforcement": "active",
  "conditions": {
    "ref_name": {
      "include": ["~DEFAULT_BRANCH"],
      "exclude": []
    }
  },
  "rules": [
    { "type": "deletion" },
    { "type": "non_fast_forward" },
    {
      "type": "pull_request",
      "parameters": {
        "required_approving_review_count": 0,
        "dismiss_stale_reviews_on_push": false,
        "require_code_owner_review": false,
        "require_last_push_approval": false,
        "required_review_thread_resolution": false
      }
    },
    {
      "type": "required_status_checks",
      "parameters": {
        "strict_required_status_checks_policy": false,
        "do_not_enforce_on_create": false,
        "required_status_checks": [
          { "context": "CI" }
        ]
      }
    }
  ]
}
JSON

  CERT_ENV_PAYLOAD='{"deployment_branch_policy":{"protected_branches":false,"custom_branch_policies":true}}'

  for REPO in "${REPOS[@]}"; do
    FULL_REPO="${ORG}/${REPO}"
    echo "==> [GitHub] Configuring trunk merge settings on '${FULL_REPO}'..."
    run gh api -X PATCH "repos/${FULL_REPO}" \
      -F allow_squash_merge=true \
      -F allow_merge_commit=false \
      -F allow_rebase_merge=false \
      -F delete_branch_on_merge=true >/dev/null

    echo "==> [GitHub] Ensuring 'cert' and 'prod' environments (restricted to 'main') on '${FULL_REPO}'..."
    if [[ "$DRY_RUN" == true ]]; then
      printf '[dry-run] gh api -X PUT repos/%s/environments/cert\n' "$FULL_REPO"
      printf '[dry-run] ensure deployment branch policy main on %s/environments/cert\n' "$FULL_REPO"
      printf '[dry-run] gh api -X PUT repos/%s/environments/prod\n' "$FULL_REPO"
      printf '[dry-run] ensure deployment branch policy main on %s/environments/prod\n' "$FULL_REPO"
    else
      gh api -X PUT "repos/${FULL_REPO}/environments/cert" \
        -H "Accept: application/vnd.github+json" \
        --input - <<<"$CERT_ENV_PAYLOAD" >/dev/null
      gh api -X PUT "repos/${FULL_REPO}/environments/prod" \
        -H "Accept: application/vnd.github+json" \
        --input - <<<"$PROD_ENV_PAYLOAD" >/dev/null

      for ENV_NAME in cert prod; do
        POLICY_EXISTS="$(gh api "repos/${FULL_REPO}/environments/${ENV_NAME}/deployment-branch-policies" \
          --jq '.branch_policies[]? | select(.name == "main" and .type == "branch") | .id' | tr -d '\r' | head -n 1 || true)"
        if [[ -z "$POLICY_EXISTS" ]]; then
          gh api -X POST "repos/${FULL_REPO}/environments/${ENV_NAME}/deployment-branch-policies" \
            -H "Accept: application/vnd.github+json" \
            --input - <<<'{"name":"main","type":"branch"}' >/dev/null
        fi
      done
    fi

    if [[ -n "$GCP_PROJECT_ID" && -n "$WIF_PROVIDER_FULL" && -n "$SA_EMAIL" ]]; then
      echo "==> [GitHub] Setting GCP deployment variables on '${FULL_REPO}'..."
      run gh variable set GCP_PROJECT_ID -R "$FULL_REPO" --body "$GCP_PROJECT_ID"
      run gh variable set GCP_REGION -R "$FULL_REPO" --body "$GCP_REGION"
      run gh variable set ARTIFACT_REGISTRY_REPO -R "$FULL_REPO" --body "$AR_REPO"
      run gh variable set WIF_PROVIDER -R "$FULL_REPO" --body "$WIF_PROVIDER_FULL"
      run gh variable set WIF_SERVICE_ACCOUNT -R "$FULL_REPO" --body "$SA_EMAIL"

      if [[ "$REPO" == "fractanomics-back" ]]; then
        run gh variable set HISTORY_GCS_BUCKET -R "$FULL_REPO" --body "$HISTORY_BUCKET"
        run gh variable set AUTH_GCS_BUCKET -R "$FULL_REPO" --body "$AUTH_BUCKET"
        run gh variable set BACK_RUNTIME_SERVICE_ACCOUNT -R "$FULL_REPO" --body "$RUNTIME_SA_EMAIL"
        run gh variable set SYNC_RUNNER_SERVICE_ACCOUNT -R "$FULL_REPO" --body "$SYNC_SA_EMAIL"
      fi
    fi

    echo "==> [GitHub] Ensuring solo-friendly trunk ruleset on '${FULL_REPO}' (main)..."
    if [[ "$DRY_RUN" == true ]]; then
      printf '[dry-run] upsert ruleset fractanomics-trunk-main on %s\n' "$FULL_REPO"
    else
      EXISTING_ID="$(gh api "repos/${FULL_REPO}/rulesets" --jq '.[] | select(.name == "fractanomics-trunk-main") | .id' | tr -d '\r' | head -n 1 || true)"
      if [[ -n "$EXISTING_ID" ]]; then
        gh api -X PUT "repos/${FULL_REPO}/rulesets/${EXISTING_ID}" \
          -H "Accept: application/vnd.github+json" \
          --input - <<<"$RULESET_PAYLOAD" >/dev/null
      else
        gh api -X POST "repos/${FULL_REPO}/rulesets" \
          -H "Accept: application/vnd.github+json" \
          --input - <<<"$RULESET_PAYLOAD" >/dev/null
      fi
    fi
  done
fi

echo
echo "Bootstrap complete!"
if [[ -n "$GCP_PROJECT_ID" ]]; then
  echo "  GCP Project:         ${GCP_PROJECT_ID}"
  echo "  GCP Region:          ${GCP_REGION}"
  echo "  Artifact Registry:   ${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT_ID}/${AR_REPO}"
  echo "  History GCS Bucket:  gs://${HISTORY_BUCKET}"
  echo "  Auth GCS Bucket:     gs://${AUTH_BUCKET}"
  echo "  Deployer SA:         ${SA_EMAIL}"
  echo "  Runtime SA:          ${RUNTIME_SA_EMAIL}"
  echo "  Sync Runner SA:      ${SYNC_SA_EMAIL}"
  echo "  WIF Provider:        ${WIF_PROVIDER_FULL}"
fi
echo "Next steps:"
echo "  1. Merge/deploy fractanomics-back to main first -> deploys fractanomics-back-cert, sync job, scheduler & initial 1D backfill"
echo "  2. Merge/deploy fractanomics-front to main next  -> resolves backend URL & creates fractanomics-front-cert"
