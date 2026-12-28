<#
.SYNOPSIS
  Idempotent bootstrap script for Fractanomics (fractanomics-back + fractanomics-front).

.DESCRIPTION
  Provisions GCP (APIs, Artifact Registry, GCS 1D History Bucket, Runtime/Sync Service Accounts,
  Cloud Scheduler role, Keyless GitHub OIDC WIF) and GitHub (squash-only trunk settings,
  cert/prod environments, repo vars, main ruleset).
  Compatible with Windows PowerShell 5.1 and PowerShell 7+. Requires only gcloud and gh.
#>
[CmdletBinding()]
param(
    [string]$Project = $env:GCP_PROJECT_ID,
    [string]$Region = "europe-west1",
    [string]$Org = "AntaresAndBharani",
    [string]$ArRepo = "fractanomics",
    [string]$HistoryBucket = $env:HISTORY_GCS_BUCKET,
    [string]$ProdReviewer = "",
    [switch]$GcpOnly,
    [switch]$GithubOnly,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$PoolId = "github-actions"
$ProviderId = "github-oidc"
$SaName = "fractanomics-deployer"
$RuntimeSaName = "fractanomics-back-runtime"
$SyncSaName = "fractanomics-sync-runner"
$Repos = @("fractanomics-back", "fractanomics-front")

if ($GcpOnly -and $GithubOnly) {
    throw "Error: -GcpOnly and -GithubOnly cannot be combined."
}

if (-not $GithubOnly -and [string]::IsNullOrWhiteSpace($Project)) {
    throw "Error: -Project <GCP_PROJECT_ID> is required unless -GithubOnly is set."
}

if ($Org -notmatch '^[A-Za-z0-9._-]+$') {
    throw "Error: invalid GitHub org/owner '$Org'."
}

if (-not [string]::IsNullOrWhiteSpace($Project) -and $Project -notmatch '^[A-Za-z0-9][A-Za-z0-9.:_-]*$') {
    throw "Error: invalid GCP project ID '$Project'."
}

if ([string]::IsNullOrWhiteSpace($HistoryBucket) -and -not [string]::IsNullOrWhiteSpace($Project)) {
    $safeProject = $Project.ToLowerInvariant().Replace(":", "-")
    $HistoryBucket = "fractanomics-market-data-$safeProject"
}

if (-not [string]::IsNullOrWhiteSpace($HistoryBucket) -and $HistoryBucket -notmatch '^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$') {
    throw "Error: invalid GCS bucket name '$HistoryBucket'."
}

$AuthBucket = $env:AUTH_GCS_BUCKET
if ([string]::IsNullOrWhiteSpace($AuthBucket) -and -not [string]::IsNullOrWhiteSpace($Project)) {
    $safeProject = $Project.ToLowerInvariant() -replace '[^a-z0-9-]', '-'
    $AuthBucket = "fractanomics-auth-$safeProject"
}
if (-not [string]::IsNullOrWhiteSpace($AuthBucket) -and $AuthBucket -notmatch '^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$') {
    throw "Error: invalid auth GCS bucket name '$AuthBucket'."
}

function Assert-CliAvailable {
    param([Parameter(Mandatory = $true)][string]$Name)
    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "Error: required CLI '$Name' is not installed or not on PATH."
    }
}

if (-not $DryRun) {
    if (-not $GithubOnly) { Assert-CliAvailable -Name "gcloud" }
    if (-not $GcpOnly) { Assert-CliAvailable -Name "gh" }
}

$TempFiles = New-Object System.Collections.Generic.List[string]

function New-Utf8NoBomJsonFile {
    param([Parameter(Mandatory = $true)]$Data)
    $path = [System.IO.Path]::Combine(
        [System.IO.Path]::GetTempPath(),
        "fractanomics-" + [System.Guid]::NewGuid().ToString("N") + ".json"
    )
    $TempFiles.Add($path)
    $json = ConvertTo-Json -InputObject $Data -Depth 10 -Compress
    $encoding = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($path, $json, $encoding)
    return $path
}

function Invoke-External {
    param(
        [Parameter(Mandatory = $true)][string]$Command,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [switch]$QuietOutput
    )
    if ($DryRun) {
        Write-Host "[dry-run] $Command $($Arguments -join ' ')"
        return ""
    }
    $prevPref = $ErrorActionPreference
    try {
        # PowerShell 5.1 turns native command stderr into terminating errors under Stop
        $ErrorActionPreference = "Continue"
        if ($QuietOutput) {
            & $Command @Arguments | Out-Null
            $exitCode = $LASTEXITCODE
            if ($exitCode -ne 0) {
                throw "Command failed (exit $exitCode): $Command $($Arguments -join ' ')"
            }
            return ""
        }
        $output = & $Command @Arguments
        $exitCode = $LASTEXITCODE
        if ($exitCode -ne 0) {
            throw "Command failed (exit $exitCode): $Command $($Arguments -join ' ')"
        }
        if ($null -eq $output) {
            return ""
        }
        return (($output | Out-String).Trim())
    }
    finally {
        $ErrorActionPreference = $prevPref
    }
}

function Test-ExternalExists {
    param(
        [Parameter(Mandatory = $true)][string]$Command,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )
    if ($DryRun) {
        return $false
    }
    $prevPref = $ErrorActionPreference
    try {
        # PowerShell 5.1 treats stderr from native commands as terminating under Stop
        $ErrorActionPreference = "Continue"
        & $Command @Arguments *> $null
        return ($LASTEXITCODE -eq 0)
    }
    finally {
        $ErrorActionPreference = $prevPref
    }
}

try {
    $WifProviderFull = ""
    $SaEmail = ""
    $RuntimeSaEmail = ""
    $SyncSaEmail = ""

    if (-not $GithubOnly) {
        $SaEmail = "$SaName@$Project.iam.gserviceaccount.com"
        $RuntimeSaEmail = "$RuntimeSaName@$Project.iam.gserviceaccount.com"
        $SyncSaEmail = "$SyncSaName@$Project.iam.gserviceaccount.com"

        Write-Host "==> [GCP] Enabling required APIs on project '$Project'..."
        Invoke-External -Command "gcloud" -Arguments @(
            "services", "enable",
            "run.googleapis.com",
            "artifactregistry.googleapis.com",
            "storage.googleapis.com",
            "cloudscheduler.googleapis.com",
            "secretmanager.googleapis.com",
            "iam.googleapis.com",
            "iamcredentials.googleapis.com",
            "cloudresourcemanager.googleapis.com",
            "--project=$Project"
        ) | Out-Null

        if ($DryRun) {
            $GcpProjectNumber = "000000000000"
        }
        else {
            $GcpProjectNumber = Invoke-External -Command "gcloud" -Arguments @(
                "projects", "describe", $Project, "--format=value(projectNumber)"
            )
            if ($GcpProjectNumber -notmatch '^\d+$') {
                throw "Error: could not resolve numeric projectNumber for GCP project '$Project'."
            }
        }

        Write-Host "==> [GCP] Ensuring Artifact Registry repository '$ArRepo' in '$Region'..."
        $arExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "artifacts", "repositories", "describe", $ArRepo,
            "--location=$Region", "--project=$Project"
        )
        if (-not $arExists) {
            Invoke-External -Command "gcloud" -Arguments @(
                "artifacts", "repositories", "create", $ArRepo,
                "--repository-format=docker",
                "--location=$Region",
                "--description=Fractanomics container images",
                "--project=$Project"
            ) | Out-Null
        }
        else {
            Write-Host "    Artifact Registry repo '$ArRepo' already exists."
        }

        $cleanupPolicy = @(
            @{
                name      = "delete-untagged-14d"
                action    = @{ type = "Delete" }
                condition = @{ tagState = "untagged"; olderThan = "14d" }
            },
            @{
                name      = "delete-pr-previews-14d"
                action    = @{ type = "Delete" }
                condition = @{ tagState = "tagged"; tagPrefixes = @("pr-"); olderThan = "14d" }
            },
            @{
                name               = "keep-recent-10"
                action             = @{ type = "Keep" }
                mostRecentVersions = @{ keepCount = 10 }
            }
        )
        $policyFile = New-Utf8NoBomJsonFile -Data $cleanupPolicy

        Write-Host "==> [GCP] Applying Artifact Registry cleanup policy..."
        Invoke-External -Command "gcloud" -Arguments @(
            "artifacts", "repositories", "set-cleanup-policies", $ArRepo,
            "--location=$Region",
            "--policy=$policyFile",
            "--no-dry-run",
            "--project=$Project"
        ) | Out-Null

        Write-Host "==> [GCP] Ensuring GCS 1D history & portfolio bucket 'gs://$HistoryBucket' in '$Region'..."
        $bucketExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "storage", "buckets", "describe", "gs://$HistoryBucket", "--project=$Project"
        )
        if (-not $bucketExists) {
            Invoke-External -Command "gcloud" -Arguments @(
                "storage", "buckets", "create", "gs://$HistoryBucket",
                "--location=$Region",
                "--uniform-bucket-level-access",
                "--public-access-prevention",
                "--project=$Project"
            ) | Out-Null
        }
        else {
            Write-Host "    GCS bucket 'gs://$HistoryBucket' already exists."
        }

        $lifecycleConfig = @{
            lifecycle = @{
                rule = @(
                    @{
                        action    = @{ type = "Delete" }
                        condition = @{
                            age           = 14
                            matchesPrefix = @("pr-previews/")
                        }
                    },
                    @{
                        action    = @{ type = "Delete" }
                        condition = @{
                            age           = 30
                            matchesPrefix = @("cert/candles-ondemand/", "prod/candles-ondemand/")
                        }
                    }
                )
            }
        }
        $lifecycleFile = New-Utf8NoBomJsonFile -Data $lifecycleConfig
        Write-Host "==> [GCP] Applying 14-day pr-previews/ and 30-day candles-ondemand/ lifecycle rules to 'gs://$HistoryBucket'..."
        Invoke-External -Command "gcloud" -Arguments @(
            "storage", "buckets", "update", "gs://$HistoryBucket",
            "--lifecycle-file=$lifecycleFile",
            "--project=$Project"
        ) | Out-Null

        Write-Host "==> [GCP] Ensuring deployer service account '$SaEmail'..."
        $saExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "iam", "service-accounts", "describe", $SaEmail, "--project=$Project"
        )
        if (-not $saExists) {
            Invoke-External -Command "gcloud" -Arguments @(
                "iam", "service-accounts", "create", $SaName,
                "--display-name=Fractanomics GitHub Actions Deployer",
                "--project=$Project"
            ) | Out-Null
        }
        else {
            Write-Host "    Service account '$SaEmail' already exists."
        }

        foreach ($role in @("roles/run.admin", "roles/artifactregistry.writer", "roles/iam.serviceAccountUser", "roles/cloudscheduler.admin")) {
            Write-Host "    Granting $role to $SaEmail..."
            Invoke-External -Command "gcloud" -Arguments @(
                "projects", "add-iam-policy-binding", $Project,
                "--member=serviceAccount:$SaEmail",
                "--role=$role",
                "--condition=None",
                "--quiet"
            ) -QuietOutput | Out-Null
        }

        Write-Host "==> [GCP] Ensuring backend runtime service account '$RuntimeSaEmail'..."
        $runtimeSaExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "iam", "service-accounts", "describe", $RuntimeSaEmail, "--project=$Project"
        )
        if (-not $runtimeSaExists) {
            Invoke-External -Command "gcloud" -Arguments @(
                "iam", "service-accounts", "create", $RuntimeSaName,
                "--display-name=Fractanomics Backend Runtime",
                "--project=$Project"
            ) | Out-Null
        }
        else {
            Write-Host "    Service account '$RuntimeSaEmail' already exists."
        }
        Write-Host "    Granting roles/storage.objectViewer on gs://$HistoryBucket to $RuntimeSaEmail..."
        Invoke-External -Command "gcloud" -Arguments @(
            "storage", "buckets", "add-iam-policy-binding", "gs://$HistoryBucket",
            "--member=serviceAccount:$RuntimeSaEmail",
            "--role=roles/storage.objectViewer",
            "--condition=None",
            "--project=$Project"
        ) -QuietOutput | Out-Null

        $portfolioPrefixCond = "resource.name.startsWith('projects/_/buckets/$HistoryBucket/objects/cert/portfolios/') || resource.name.startsWith('projects/_/buckets/$HistoryBucket/objects/prod/portfolios/') || resource.name.startsWith('projects/_/buckets/$HistoryBucket/objects/cert/candles-ondemand/') || resource.name.startsWith('projects/_/buckets/$HistoryBucket/objects/prod/candles-ondemand/') || resource.name.startsWith('projects/_/buckets/$HistoryBucket/objects/pr-previews/')"
        $portfolioIamFlagsFile = New-Utf8NoBomJsonFile -Data @{
            "--member"    = "serviceAccount:$RuntimeSaEmail"
            "--role"      = "roles/storage.objectUser"
            "--condition" = "expression=$portfolioPrefixCond,title=fractanomics_portfolio_prefixes"
            "--project"   = $Project
        }
        Write-Host "    Granting conditional roles/storage.objectUser on portfolio and on-demand prefixes to $RuntimeSaEmail..."
        Invoke-External -Command "gcloud" -Arguments @(
            "storage", "buckets", "add-iam-policy-binding", "gs://$HistoryBucket",
            "--flags-file=$portfolioIamFlagsFile"
        ) -QuietOutput | Out-Null

        Write-Host "==> [GCP] Ensuring dedicated private auth GCS bucket 'gs://$AuthBucket' in '$Region'..."
        $authBucketExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "storage", "buckets", "describe", "gs://$AuthBucket", "--project=$Project"
        )
        if (-not $authBucketExists) {
            Invoke-External -Command "gcloud" -Arguments @(
                "storage", "buckets", "create", "gs://$AuthBucket",
                "--location=$Region",
                "--uniform-bucket-level-access",
                "--public-access-prevention",
                "--project=$Project"
            ) | Out-Null
        }
        else {
            Write-Host "    GCS bucket 'gs://$AuthBucket' already exists."
        }
        Write-Host "    Granting roles/storage.objectUser on gs://$AuthBucket strictly to $RuntimeSaEmail..."
        Invoke-External -Command "gcloud" -Arguments @(
            "storage", "buckets", "add-iam-policy-binding", "gs://$AuthBucket",
            "--member=serviceAccount:$RuntimeSaEmail",
            "--role=roles/storage.objectUser",
            "--condition=None",
            "--project=$Project"
        ) -QuietOutput | Out-Null

        Write-Host "==> [GCP] Ensuring Secret Manager placeholders for transactional email credentials..."
        foreach ($secretName in @("resend-api-key", "auth-email-from")) {
            $secretExists = Test-ExternalExists -Command "gcloud" -Arguments @(
                "secrets", "describe", $secretName, "--project=$Project"
            )
            if (-not $secretExists) {
                Invoke-External -Command "gcloud" -Arguments @(
                    "secrets", "create", $secretName,
                    "--replication-policy=automatic",
                    "--project=$Project"
                ) | Out-Null
            }
            Invoke-External -Command "gcloud" -Arguments @(
                "secrets", "add-iam-policy-binding", $secretName,
                "--member=serviceAccount:$RuntimeSaEmail",
                "--role=roles/secretmanager.secretAccessor",
                "--project=$Project"
            ) -QuietOutput | Out-Null
        }

        Write-Host "==> [GCP] Ensuring daily history sync service account '$SyncSaEmail'..."
        $syncSaExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "iam", "service-accounts", "describe", $SyncSaEmail, "--project=$Project"
        )
        if (-not $syncSaExists) {
            Invoke-External -Command "gcloud" -Arguments @(
                "iam", "service-accounts", "create", $SyncSaName,
                "--display-name=Fractanomics Daily History Sync Runner",
                "--project=$Project"
            ) | Out-Null
        }
        else {
            Write-Host "    Service account '$SyncSaEmail' already exists."
        }
        Write-Host "    Granting roles/storage.objectUser on gs://$HistoryBucket to $SyncSaEmail..."
        Invoke-External -Command "gcloud" -Arguments @(
            "storage", "buckets", "add-iam-policy-binding", "gs://$HistoryBucket",
            "--member=serviceAccount:$SyncSaEmail",
            "--role=roles/storage.objectUser",
            "--condition=None",
            "--project=$Project"
        ) -QuietOutput | Out-Null
        Write-Host "    Granting roles/run.invoker to $SyncSaEmail..."
        Invoke-External -Command "gcloud" -Arguments @(
            "projects", "add-iam-policy-binding", $Project,
            "--member=serviceAccount:$SyncSaEmail",
            "--role=roles/run.invoker",
            "--condition=None",
            "--quiet"
        ) -QuietOutput | Out-Null

        Write-Host "==> [GCP] Ensuring Workload Identity Pool '$PoolId'..."
        $poolExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "iam", "workload-identity-pools", "describe", $PoolId,
            "--location=global", "--project=$Project"
        )
        if (-not $poolExists) {
            Invoke-External -Command "gcloud" -Arguments @(
                "iam", "workload-identity-pools", "create", $PoolId,
                "--location=global",
                "--display-name=GitHub Actions OIDC Pool",
                "--project=$Project"
            ) | Out-Null
        }
        else {
            Write-Host "    Workload Identity Pool '$PoolId' already exists."
        }

        $attrCond = "attribute.repository == '$Org/fractanomics-back' || attribute.repository == '$Org/fractanomics-front'"
        $attrMap = @{
            "google.subject"             = "assertion.sub"
            "attribute.actor"            = "assertion.actor"
            "attribute.repository"       = "assertion.repository"
            "attribute.repository_owner" = "assertion.repository_owner"
        }

        Write-Host "==> [GCP] Ensuring OIDC Provider '$ProviderId'..."
        $providerExists = Test-ExternalExists -Command "gcloud" -Arguments @(
            "iam", "workload-identity-pools", "providers", "describe", $ProviderId,
            "--workload-identity-pool=$PoolId", "--location=global", "--project=$Project"
        )
        if (-not $providerExists) {
            $wifFlags = @{
                "--location"               = "global"
                "--workload-identity-pool" = $PoolId
                "--display-name"           = "GitHub Actions OIDC"
                "--issuer-uri"             = "https://token.actions.githubusercontent.com"
                "--attribute-mapping"      = $attrMap
                "--attribute-condition"    = $attrCond
                "--project"                = $Project
            }
            $wifFlagsFile = New-Utf8NoBomJsonFile -Data $wifFlags
            Invoke-External -Command "gcloud" -Arguments @(
                "iam", "workload-identity-pools", "providers", "create-oidc", $ProviderId,
                "--flags-file=$wifFlagsFile"
            ) | Out-Null
        }
        else {
            $wifFlags = @{
                "--location"               = "global"
                "--workload-identity-pool" = $PoolId
                "--attribute-mapping"      = $attrMap
                "--attribute-condition"    = $attrCond
                "--project"                = $Project
            }
            $wifFlagsFile = New-Utf8NoBomJsonFile -Data $wifFlags
            Invoke-External -Command "gcloud" -Arguments @(
                "iam", "workload-identity-pools", "providers", "update-oidc", $ProviderId,
                "--flags-file=$wifFlagsFile"
            ) | Out-Null
        }

        $WifProviderFull = "projects/$GcpProjectNumber/locations/global/workloadIdentityPools/$PoolId/providers/$ProviderId"

        foreach ($repo in $Repos) {
            Write-Host "    Binding Workload Identity User for $Org/$repo..."
            $member = "principalSet://iam.googleapis.com/projects/$GcpProjectNumber/locations/global/workloadIdentityPools/$PoolId/attribute.repository/$Org/$repo"
            Invoke-External -Command "gcloud" -Arguments @(
                "iam", "service-accounts", "add-iam-policy-binding", $SaEmail,
                "--project=$Project",
                "--role=roles/iam.workloadIdentityUser",
                "--member=$member",
                "--condition=None",
                "--quiet"
            ) -QuietOutput | Out-Null
        }
    }

    if (-not $GcpOnly) {
        $certEnvObj = @{
            deployment_branch_policy = @{
                protected_branches     = $false
                custom_branch_policies = $true
            }
        }
        $certEnvFile = New-Utf8NoBomJsonFile -Data $certEnvObj

        if ([string]::IsNullOrWhiteSpace($ProdReviewer)) {
            $prodEnvObj = $certEnvObj
        }
        else {
            if ($DryRun) {
                $reviewerId = 123456
            }
            else {
                $rawId = Invoke-External -Command "gh" -Arguments @("api", "users/$ProdReviewer", "--jq", ".id")
                if ($rawId -notmatch '^\d+$') {
                    throw "Error: could not resolve numeric GitHub ID for reviewer '$ProdReviewer'."
                }
                $reviewerId = [int64]$rawId
            }
            $prodEnvObj = @{
                wait_timer               = 0
                reviewers                = @(@{ type = "User"; id = $reviewerId })
                deployment_branch_policy = @{
                    protected_branches     = $false
                    custom_branch_policies = $true
                }
            }
        }
        $prodEnvFile = New-Utf8NoBomJsonFile -Data $prodEnvObj
        $branchPolicyFile = New-Utf8NoBomJsonFile -Data @{ name = "main"; type = "branch" }

        $rulesetObj = @{
            name        = "fractanomics-trunk-main"
            target      = "branch"
            enforcement = "active"
            conditions  = @{
                ref_name = @{
                    include = @("~DEFAULT_BRANCH")
                    exclude = @()
                }
            }
            rules       = @(
                @{ type = "deletion" },
                @{ type = "non_fast_forward" },
                @{
                    type       = "pull_request"
                    parameters = @{
                        required_approving_review_count   = 0
                        dismiss_stale_reviews_on_push     = $false
                        require_code_owner_review         = $false
                        require_last_push_approval        = $false
                        required_review_thread_resolution = $false
                    }
                },
                @{
                    type       = "required_status_checks"
                    parameters = @{
                        strict_required_status_checks_policy = $false
                        do_not_enforce_on_create             = $false
                        required_status_checks               = @(@{ context = "CI" })
                    }
                }
            )
        }
        $rulesetFile = New-Utf8NoBomJsonFile -Data $rulesetObj

        foreach ($repo in $Repos) {
            $fullRepo = "$Org/$repo"
            Write-Host "==> [GitHub] Configuring trunk merge settings on '$fullRepo'..."
            Invoke-External -Command "gh" -Arguments @(
                "api", "-X", "PATCH", "repos/$fullRepo",
                "-F", "allow_squash_merge=true",
                "-F", "allow_merge_commit=false",
                "-F", "allow_rebase_merge=false",
                "-F", "delete_branch_on_merge=true"
            ) -QuietOutput | Out-Null

            Write-Host "==> [GitHub] Ensuring 'cert' and 'prod' environments (restricted to 'main') on '$fullRepo'..."
            if ($DryRun) {
                Write-Host "[dry-run] gh api -X PUT repos/$fullRepo/environments/cert"
                Write-Host "[dry-run] ensure deployment branch policy main on $fullRepo/environments/cert"
                Write-Host "[dry-run] gh api -X PUT repos/$fullRepo/environments/prod"
                Write-Host "[dry-run] ensure deployment branch policy main on $fullRepo/environments/prod"
            }
            else {
                Invoke-External -Command "gh" -Arguments @(
                    "api", "-X", "PUT", "repos/$fullRepo/environments/cert",
                    "-H", "Accept: application/vnd.github+json",
                    "--input", $certEnvFile
                ) -QuietOutput | Out-Null
                Invoke-External -Command "gh" -Arguments @(
                    "api", "-X", "PUT", "repos/$fullRepo/environments/prod",
                    "-H", "Accept: application/vnd.github+json",
                    "--input", $prodEnvFile
                ) -QuietOutput | Out-Null

                foreach ($envName in @("cert", "prod")) {
                    $policiesRaw = Invoke-External -Command "gh" -Arguments @(
                        "api", "repos/$fullRepo/environments/$envName/deployment-branch-policies"
                    )
                    $matchingPolicy = $null
                    if (-not [string]::IsNullOrWhiteSpace($policiesRaw)) {
                        $policiesObj = $policiesRaw | ConvertFrom-Json
                        if ($null -ne $policiesObj -and
                            ($policiesObj.PSObject.Properties.Name -contains "branch_policies") -and
                            $null -ne $policiesObj.branch_policies) {
                            $matchingPolicy = @($policiesObj.branch_policies) | Where-Object {
                                $null -ne $_ -and
                                ($_.PSObject.Properties.Name -contains "name") -and $_.name -eq "main" -and
                                ($_.PSObject.Properties.Name -contains "type") -and $_.type -eq "branch"
                            } | Select-Object -First 1
                        }
                    }
                    if ($null -eq $matchingPolicy) {
                        Invoke-External -Command "gh" -Arguments @(
                            "api", "-X", "POST", "repos/$fullRepo/environments/$envName/deployment-branch-policies",
                            "-H", "Accept: application/vnd.github+json",
                            "--input", $branchPolicyFile
                        ) -QuietOutput | Out-Null
                    }
                }
            }

            if (-not [string]::IsNullOrWhiteSpace($Project) -and
                -not [string]::IsNullOrWhiteSpace($WifProviderFull) -and
                -not [string]::IsNullOrWhiteSpace($SaEmail)) {
                Write-Host "==> [GitHub] Setting GCP deployment variables on '$fullRepo'..."
                Invoke-External -Command "gh" -Arguments @("variable", "set", "GCP_PROJECT_ID", "-R", $fullRepo, "--body", $Project) | Out-Null
                Invoke-External -Command "gh" -Arguments @("variable", "set", "GCP_REGION", "-R", $fullRepo, "--body", $Region) | Out-Null
                Invoke-External -Command "gh" -Arguments @("variable", "set", "ARTIFACT_REGISTRY_REPO", "-R", $fullRepo, "--body", $ArRepo) | Out-Null
                Invoke-External -Command "gh" -Arguments @("variable", "set", "WIF_PROVIDER", "-R", $fullRepo, "--body", $WifProviderFull) | Out-Null
                Invoke-External -Command "gh" -Arguments @("variable", "set", "WIF_SERVICE_ACCOUNT", "-R", $fullRepo, "--body", $SaEmail) | Out-Null

                if ($repo -eq "fractanomics-back") {
                    Invoke-External -Command "gh" -Arguments @("variable", "set", "HISTORY_GCS_BUCKET", "-R", $fullRepo, "--body", $HistoryBucket) | Out-Null
                    Invoke-External -Command "gh" -Arguments @("variable", "set", "AUTH_GCS_BUCKET", "-R", $fullRepo, "--body", $AuthBucket) | Out-Null
                    Invoke-External -Command "gh" -Arguments @("variable", "set", "BACK_RUNTIME_SERVICE_ACCOUNT", "-R", $fullRepo, "--body", $RuntimeSaEmail) | Out-Null
                    Invoke-External -Command "gh" -Arguments @("variable", "set", "SYNC_RUNNER_SERVICE_ACCOUNT", "-R", $fullRepo, "--body", $SyncSaEmail) | Out-Null
                }
            }

            Write-Host "==> [GitHub] Ensuring solo-friendly trunk ruleset on '$fullRepo' (main)..."
            if ($DryRun) {
                Write-Host "[dry-run] upsert ruleset fractanomics-trunk-main on $fullRepo"
            }
            else {
                $rulesetsRaw = Invoke-External -Command "gh" -Arguments @(
                    "api", "repos/$fullRepo/rulesets"
                )
                $existingId = $null
                if (-not [string]::IsNullOrWhiteSpace($rulesetsRaw)) {
                    $parsedRulesets = $rulesetsRaw | ConvertFrom-Json
                    if ($null -ne $parsedRulesets) {
                        $matchedRuleset = @($parsedRulesets) | Where-Object {
                            $null -ne $_ -and
                            ($_.PSObject.Properties.Name -contains "name") -and
                            $_.name -eq "fractanomics-trunk-main"
                        } | Select-Object -First 1
                        if ($null -ne $matchedRuleset -and ($matchedRuleset.PSObject.Properties.Name -contains "id")) {
                            $existingId = [string]$matchedRuleset.id
                        }
                    }
                }
                if (-not [string]::IsNullOrWhiteSpace($existingId)) {
                    Invoke-External -Command "gh" -Arguments @(
                        "api", "-X", "PUT", "repos/$fullRepo/rulesets/$existingId",
                        "-H", "Accept: application/vnd.github+json",
                        "--input", $rulesetFile
                    ) -QuietOutput | Out-Null
                }
                else {
                    Invoke-External -Command "gh" -Arguments @(
                        "api", "-X", "POST", "repos/$fullRepo/rulesets",
                        "-H", "Accept: application/vnd.github+json",
                        "--input", $rulesetFile
                    ) -QuietOutput | Out-Null
                }
            }
        }
    }

    Write-Host ""
    Write-Host "Bootstrap complete!"
    if (-not [string]::IsNullOrWhiteSpace($Project)) {
        Write-Host "  GCP Project:         $Project"
        Write-Host "  GCP Region:          $Region"
        Write-Host "  Artifact Registry:   $Region-docker.pkg.dev/$Project/$ArRepo"
        Write-Host "  History GCS Bucket:  gs://$HistoryBucket"
        Write-Host "  Deployer SA:         $SaEmail"
        Write-Host "  Runtime SA:          $RuntimeSaEmail"
        Write-Host "  Sync Runner SA:      $SyncSaEmail"
        Write-Host "  WIF Provider:        $WifProviderFull"
    }
    Write-Host "Next steps:"
    Write-Host "  1. Trigger or merge fractanomics-back deploy-cert -> deploys fractanomics-back-cert, sync job, scheduler & initial 1D backfill"
    Write-Host "  2. Trigger or merge fractanomics-front deploy-cert -> resolves backend URL & creates fractanomics-front-cert"
}
finally {
    foreach ($tmp in $TempFiles) {
        if (Test-Path -LiteralPath $tmp) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
    }
}
