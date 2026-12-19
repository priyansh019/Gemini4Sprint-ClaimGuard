$ErrorActionPreference = "Stop"

# Resolve script directory
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

# Resolve gcloud executable (PATH first, then Windows Cloud SDK default path)
$GcloudCmd = Get-Command gcloud -ErrorAction SilentlyContinue
if ($GcloudCmd) {
    $GcloudBin = $GcloudCmd.Source
} elseif (Test-Path "$env:LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd") {
    $GcloudBin = "$env:LOCALAPPDATA\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"
} elseif (Test-Path "$env:ProgramFiles\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd") {
    $GcloudBin = "$env:ProgramFiles\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd"
} else {
    Write-Error "gcloud CLI not found in PATH or standard Windows Cloud SDK locations."
    exit 1
}

# Pin ClaimGuard NHCX project and resource constants
$ProjectId = "geminisprint26del-4661"
$Region = "asia-south1"
$BucketName = "claimguard-nhcx-geminisprint26del-4661"
$ArRepo = "claimguard-nhcx"
$RunnerSaName = "claimguard-runner"
$BuilderSaName = "claimguard-builder"
$RunnerSaEmail = "$RunnerSaName@$ProjectId.iam.gserviceaccount.com"
$BuilderSaEmail = "$BuilderSaName@$ProjectId.iam.gserviceaccount.com"
$LifecycleFile = Join-Path $ScriptDir "gcs-lifecycle.json"
$PendingAdminCmds = New-Object System.Collections.Generic.List[string]

function Invoke-Gcloud {
    param([string[]]$GcloudArgs)
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $output = & $GcloudBin @GcloudArgs 2>&1
    $exitCode = $LASTEXITCODE
    $ErrorActionPreference = $prevPref
    return @{
        ExitCode = $exitCode
        Output   = ($output | Out-String).Trim()
    }
}

# Configure active gcloud project and regional defaults
$null = Invoke-Gcloud @("config", "set", "core/project", $ProjectId, "--quiet")
$null = Invoke-Gcloud @("config", "set", "run/region", $Region, "--quiet")
$null = Invoke-Gcloud @("config", "set", "artifacts/location", $Region, "--quiet")

# Capture active authenticated account for IAM impersonation binding
$acctRes = Invoke-Gcloud @("config", "get-value", "core/account", "--quiet")
$ActiveAccount = $acctRes.Output
Write-Host "Active account: $ActiveAccount | Project: $ProjectId | Region: $Region"

# Fetch enabled APIs once without mutating API state
$apiRes = Invoke-Gcloud @("services", "list", "--enabled", "--project=$ProjectId", "--format=value(config.name)", "--quiet")
if ($apiRes.ExitCode -ne 0) {
    Write-Error "Failed to list enabled services: $($apiRes.Output)"
    exit 1
}
$EnabledApis = $apiRes.Output -split "`r?`n"

$RequiredApis = @(
    "aiplatform.googleapis.com",
    "run.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
    "firestore.googleapis.com",
    "secretmanager.googleapis.com",
    "iam.googleapis.com",
    "storage.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "cloudtrace.googleapis.com"
)
foreach ($api in $RequiredApis) {
    if ($EnabledApis -contains $api) {
        Write-Host "Verified enabled API: $api"
    } else {
        Write-Warning "Expected pre-enabled API is not active: $api"
    }
}

foreach ($blocked in @("orgpolicy.googleapis.com", "compute.googleapis.com")) {
    if ($EnabledApis -contains $blocked) {
        Write-Warning "Restricted API appears enabled: $blocked"
    } else {
        Write-Host "Verified disabled API: $blocked"
    }
}

# Idempotently create claimguard-runner service account
$checkRunner = Invoke-Gcloud @("iam", "service-accounts", "describe", $RunnerSaEmail, "--project=$ProjectId", "--quiet")
if ($checkRunner.ExitCode -eq 0) {
    Write-Host "Service account already exists: $RunnerSaEmail"
} else {
    $createRunner = Invoke-Gcloud @(
        "iam", "service-accounts", "create", $RunnerSaName,
        "--project=$ProjectId",
        "--display-name=ClaimGuard NHCX Cloud Run Runtime SA",
        "--description=Least-privilege runtime identity for ClaimGuard NHCX Cloud Run service",
        "--quiet"
    )
    if ($createRunner.ExitCode -ne 0) { Write-Error $createRunner.Output; exit 1 }
    Write-Host "Created service account: $RunnerSaEmail"
}

# Idempotently create claimguard-builder service account
$checkBuilder = Invoke-Gcloud @("iam", "service-accounts", "describe", $BuilderSaEmail, "--project=$ProjectId", "--quiet")
if ($checkBuilder.ExitCode -eq 0) {
    Write-Host "Service account already exists: $BuilderSaEmail"
} else {
    $createBuilder = Invoke-Gcloud @(
        "iam", "service-accounts", "create", $BuilderSaName,
        "--project=$ProjectId",
        "--display-name=ClaimGuard NHCX Build and Deploy SA",
        "--description=Least-privilege builder/deployer identity for ClaimGuard NHCX",
        "--quiet"
    )
    if ($createBuilder.ExitCode -ne 0) { Write-Error $createBuilder.Output; exit 1 }
    Write-Host "Created service account: $BuilderSaEmail"
}

function Try-ProjectIamBinding {
    param([string]$Member, [string]$Role)
    $bind = Invoke-Gcloud @(
        "projects", "add-iam-policy-binding", $ProjectId,
        "--member=$Member",
        "--role=$Role",
        "--condition=None",
        "--quiet"
    )
    if ($bind.ExitCode -ne 0) {
        Write-Host "NOTICE: Sandbox PERMISSION_DENIED for project IAM binding ($Role -> $Member). Continuing setup."
        $PendingAdminCmds.Add("gcloud projects add-iam-policy-binding $ProjectId --member=`"$Member`" --role=`"$Role`" --condition=None --quiet")
        return $false
    }
    return $true
}

# Grant minimal project-level IAM roles to claimguard-runner
$RunnerRoles = @(
    "roles/aiplatform.user",
    "roles/datastore.user",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    "roles/cloudtrace.agent"
)
$runnerBoundAll = $true
foreach ($role in $RunnerRoles) {
    if (-not (Try-ProjectIamBinding -Member "serviceAccount:$RunnerSaEmail" -Role $role)) {
        $runnerBoundAll = $false
    }
}
if ($runnerBoundAll) { Write-Host "Verified project IAM bindings for $RunnerSaEmail" }

# Grant minimal project-level IAM roles to claimguard-builder
$BuilderRoles = @(
    "roles/artifactregistry.writer",
    "roles/run.admin",
    "roles/logging.logWriter",
    "roles/storage.objectUser"
)
$builderBoundAll = $true
foreach ($role in $BuilderRoles) {
    if (-not (Try-ProjectIamBinding -Member "serviceAccount:$BuilderSaEmail" -Role $role)) {
        $builderBoundAll = $false
    }
}
if ($builderBoundAll) { Write-Host "Verified project IAM bindings for $BuilderSaEmail" }

# Allow claimguard-builder and active user to act as claimguard-runner
$saBindBuilder = Invoke-Gcloud @(
    "iam", "service-accounts", "add-iam-policy-binding", $RunnerSaEmail,
    "--project=$ProjectId",
    "--member=serviceAccount:$BuilderSaEmail",
    "--role=roles/iam.serviceAccountUser",
    "--condition=None",
    "--quiet"
)
if ($saBindBuilder.ExitCode -ne 0) {
    Write-Host "NOTICE: Sandbox PERMISSION_DENIED for SA IAM binding ($RunnerSaEmail <- $BuilderSaEmail)."
    $PendingAdminCmds.Add("gcloud iam service-accounts add-iam-policy-binding $RunnerSaEmail --project=$ProjectId --member=`"serviceAccount:$BuilderSaEmail`" --role=`"roles/iam.serviceAccountUser`" --condition=None --quiet")
} else {
    Write-Host "Verified serviceAccountUser on $RunnerSaEmail for $BuilderSaEmail"
}

if ($ActiveAccount) {
    $saBindUser = Invoke-Gcloud @(
        "iam", "service-accounts", "add-iam-policy-binding", $RunnerSaEmail,
        "--project=$ProjectId",
        "--member=user:$ActiveAccount",
        "--role=roles/iam.serviceAccountUser",
        "--condition=None",
        "--quiet"
    )
    if ($saBindUser.ExitCode -ne 0) {
        Write-Host "NOTICE: Sandbox PERMISSION_DENIED for SA IAM binding ($RunnerSaEmail <- $ActiveAccount)."
        $PendingAdminCmds.Add("gcloud iam service-accounts add-iam-policy-binding $RunnerSaEmail --project=$ProjectId --member=`"user:$ActiveAccount`" --role=`"roles/iam.serviceAccountUser`" --condition=None --quiet")
    } else {
        Write-Host "Verified serviceAccountUser on $RunnerSaEmail for $ActiveAccount"
    }
}

# Idempotently create GCS bucket in asia-south1
$checkBucket = Invoke-Gcloud @("storage", "buckets", "describe", "gs://$BucketName", "--project=$ProjectId", "--quiet")
if ($checkBucket.ExitCode -eq 0) {
    Write-Host "GCS bucket already exists: gs://$BucketName"
} else {
    $createBucket = Invoke-Gcloud @(
        "storage", "buckets", "create", "gs://$BucketName",
        "--project=$ProjectId",
        "--location=$Region",
        "--default-storage-class=STANDARD",
        "--uniform-bucket-level-access",
        "--public-access-prevention",
        "--soft-delete-duration=7d",
        "--lifecycle-file=$LifecycleFile",
        "--quiet"
    )
    if ($createBucket.ExitCode -ne 0) { Write-Error $createBucket.Output; exit 1 }
    Write-Host "Created GCS bucket: gs://$BucketName"
}

# Apply labels via update (cannot be set during bucket create)
$labelRes = Invoke-Gcloud @(
    "storage", "buckets", "update", "gs://$BucketName",
    "--project=$ProjectId",
    "--update-labels=app=claimguard-nhcx,env=sandbox",
    "--quiet"
)
if ($labelRes.ExitCode -ne 0) { Write-Error $labelRes.Output; exit 1 }

# Grant claimguard-runner bucket-scoped object access
$bucketIam = Invoke-Gcloud @(
    "storage", "buckets", "add-iam-policy-binding", "gs://$BucketName",
    "--project=$ProjectId",
    "--member=serviceAccount:$RunnerSaEmail",
    "--role=roles/storage.objectUser",
    "--quiet"
)
if ($bucketIam.ExitCode -ne 0) {
    Write-Host "NOTICE: Unable to bind bucket IAM for $RunnerSaEmail ($($bucketIam.Output))."
    $PendingAdminCmds.Add("gcloud storage buckets add-iam-policy-binding gs://$BucketName --project=$ProjectId --member=`"serviceAccount:$RunnerSaEmail`" --role=`"roles/storage.objectUser`" --quiet")
} else {
    Write-Host "Verified GCS bucket labels and IAM binding for $RunnerSaEmail"
}

# Idempotently create Artifact Registry Docker repo
$checkAr = Invoke-Gcloud @("artifacts", "repositories", "describe", $ArRepo, "--location=$Region", "--project=$ProjectId", "--quiet")
if ($checkAr.ExitCode -eq 0) {
    Write-Host "Artifact Registry repo already exists: $ArRepo"
} else {
    $createAr = Invoke-Gcloud @(
        "artifacts", "repositories", "create", $ArRepo,
        "--project=$ProjectId",
        "--location=$Region",
        "--repository-format=docker",
        "--description=ClaimGuard NHCX container images",
        "--quiet"
    )
    if ($createAr.ExitCode -ne 0) { Write-Error $createAr.Output; exit 1 }
    Write-Host "Created Artifact Registry repo: $ArRepo"
}

# Idempotently create Firestore Native (default) database in asia-south1
$checkFs = Invoke-Gcloud @("firestore", "databases", "describe", "--database=(default)", "--project=$ProjectId", "--quiet")
if ($checkFs.ExitCode -eq 0) {
    Write-Host "Firestore database (default) already exists."
} else {
    $createFs = Invoke-Gcloud @(
        "firestore", "databases", "create",
        "--project=$ProjectId",
        "--database=(default)",
        "--location=$Region",
        "--type=firestore-native",
        "--quiet"
    )
    if ($createFs.ExitCode -ne 0) { Write-Error $createFs.Output; exit 1 }
    Write-Host "Created Firestore Native database (default) in $Region"
}

# Attempt to create $5/month billing budget alert with graceful sandbox fallback
$billRes = Invoke-Gcloud @("billing", "projects", "describe", $ProjectId, "--format=value(billingAccountName)", "--quiet")
if ($billRes.ExitCode -eq 0 -and $billRes.Output) {
    $BillingId = ($billRes.Output -split "/")[-1]
    $listBudgets = Invoke-Gcloud @("billing", "budgets", "list", "--billing-account=$BillingId", "--filter=displayName:ClaimGuard-NHCX-5USD-Cap", "--format=value(name)", "--limit=1", "--quiet")
    if ($listBudgets.ExitCode -eq 0 -and $listBudgets.Output) {
        Write-Host "Budget alert already exists: $($listBudgets.Output)"
    } else {
        $createBudget = Invoke-Gcloud @(
            "billing", "budgets", "create",
            "--billing-account=$BillingId",
            "--display-name=ClaimGuard-NHCX-5USD-Cap",
            "--budget-amount=5USD",
            "--calendar-period=month",
            "--filter-projects=projects/$ProjectId",
            "--threshold-rule=percent=0.50",
            "--threshold-rule=percent=0.90",
            "--threshold-rule=percent=1.00",
            "--quiet"
        )
        if ($createBudget.ExitCode -eq 0) {
            Write-Host "Created `$5/month billing budget alert for $ProjectId."
        } else {
            Write-Host "NOTICE: Unable to create budget alert via CLI ($($createBudget.Output))."
            Write-Host "Manual Console fallback: Billing -> Budgets & alerts -> Create budget -> Scope: $ProjectId -> Amount: `$5.00 USD/month -> Thresholds: 50%, 90%, 100%."
        }
    }
} else {
    Write-Host "NOTICE: Unable to read project billing account via CLI ($($billRes.Output))."
    Write-Host "Manual Console fallback: Billing -> Budgets & alerts -> Create budget -> Scope: $ProjectId -> Amount: `$5.00 USD/month -> Thresholds: 50%, 90%, 100%."
}

if ($PendingAdminCmds.Count -gt 0) {
    Write-Host "`n=== Manual IAM Fallback Commands (Requires roles/resourcemanager.projectIamAdmin or roles/owner) ==="
    foreach ($c in $PendingAdminCmds) {
        Write-Host "  $c"
    }
}

Write-Host "`n=== Resource Verification Summary ==="
Write-Host (Invoke-Gcloud @("iam", "service-accounts", "list", "--project=$ProjectId", "--filter=email:claimguard", "--format=table(email,displayName)", "--quiet")).Output
Write-Host (Invoke-Gcloud @("storage", "buckets", "describe", "gs://$BucketName", "--project=$ProjectId", "--format=json(name,location,storage_class,uniform_bucket_level_access,public_access_prevention,soft_delete_policy,lifecycle_config,labels)", "--quiet")).Output
Write-Host (Invoke-Gcloud @("artifacts", "repositories", "describe", $ArRepo, "--location=$Region", "--project=$ProjectId", "--format=json(name,format,mode)", "--quiet")).Output
Write-Host (Invoke-Gcloud @("firestore", "databases", "list", "--project=$ProjectId", "--format=table(name,locationId,type)", "--quiet")).Output

Write-Host "`nPhase 2 infrastructure setup complete."
