param(
    [switch]$ConfirmDelete
)

$ErrorActionPreference = "Stop"

# Require explicit confirmation switch before deleting any GCP resources
if (-not $ConfirmDelete) {
    Write-Host "SAFETY GUARD: This script permanently deletes ClaimGuard NHCX resources in geminisprint26del-4661." -ForegroundColor Yellow
    Write-Host "Usage: .\infra\teardown.ps1 -ConfirmDelete"
    Write-Host ""
    Write-Host "Resources targeted for deletion:"
    Write-Host "  - Cloud Run service: claimguard-nhcx (asia-south1)"
    Write-Host "  - Cloud Monitoring alert policies labeled app=claimguard-nhcx"
    Write-Host "  - Secret Manager secret: claimguard-session-secret"
    Write-Host "  - Artifact Registry repository: claimguard-nhcx (asia-south1)"
    Write-Host "  - GCS bucket & objects: gs://claimguard-nhcx-geminisprint26del-4661"
    Write-Host "  - Firestore database: (default)"
    Write-Host "  - Project-created SAs ONLY: claimguard-runner, claimguard-builder"
    Write-Host ""
    Write-Host "NEVER deleted: 814813296602-compute@developer.gserviceaccount.com or the sandbox project."
    exit 1
}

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

# Pin ClaimGuard NHCX constants
$ProjectId = "geminisprint26del-4661"
$Region = "asia-south1"
$ServiceName = "claimguard-nhcx"
$ArRepo = "claimguard-nhcx"
$BucketUrl = "gs://claimguard-nhcx-geminisprint26del-4661"
$SecretName = "claimguard-session-secret"
$RunnerSaEmail = "claimguard-runner@$ProjectId.iam.gserviceaccount.com"
$BuilderSaEmail = "claimguard-builder@$ProjectId.iam.gserviceaccount.com"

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

function Invoke-SafeDelete {
    param([string]$Label, [string[]]$GcloudArgs)
    $res = Invoke-Gcloud $GcloudArgs
    if ($res.ExitCode -eq 0) {
        Write-Host "Deleted: $Label"
    } elseif ($res.Output -match "NOT_FOUND|not found|does not exist|404") {
        Write-Host "Already absent (skipped): $Label"
    } elseif ($res.Output -match "PERMISSION_DENIED|not authorized") {
        Write-Warning "PERMISSION_DENIED deleting $Label — delete manually in Cloud Console."
    } else {
        Write-Warning "Unexpected issue deleting $Label`: $($res.Output)"
    }
}

# 1. Delete Cloud Run service if present
$runCheck = Invoke-Gcloud @("run", "services", "describe", $ServiceName, "--region=$Region", "--project=$ProjectId", "--quiet")
if ($runCheck.ExitCode -eq 0) {
    # Delete ClaimGuard NHCX Cloud Run service
    Invoke-SafeDelete "Cloud Run service $ServiceName" @("run", "services", "delete", $ServiceName, "--region=$Region", "--project=$ProjectId", "--quiet")
} else {
    Write-Host "Already absent (skipped): Cloud Run service $ServiceName"
}

# 2. List and delete Cloud Monitoring alert policies tagged app=claimguard-nhcx
$polList = Invoke-Gcloud @("monitoring", "policies", "list", "--project=$ProjectId", "--filter=userLabels.app=`"claimguard-nhcx`"", "--format=value(name)", "--quiet")
if ($polList.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($polList.Output)) {
    foreach ($policyName in ($polList.Output -split "`r?`n")) {
        $trimmed = $policyName.Trim()
        if ($trimmed -ne "") {
            # Delete ClaimGuard NHCX Cloud Monitoring alert policy
            Invoke-SafeDelete "Monitoring policy $trimmed" @("monitoring", "policies", "delete", $trimmed, "--project=$ProjectId", "--quiet")
        }
    }
} else {
    Write-Host "No tagged Cloud Monitoring alert policies found (or permission skipped)."
}

# 3. Delete Secret Manager secret if present
$secCheck = Invoke-Gcloud @("secrets", "describe", $SecretName, "--project=$ProjectId", "--quiet")
if ($secCheck.ExitCode -eq 0) {
    # Delete Secret Manager session secret
    Invoke-SafeDelete "Secret $SecretName" @("secrets", "delete", $SecretName, "--project=$ProjectId", "--quiet")
} else {
    Write-Host "Already absent (skipped): Secret $SecretName"
}

# 4. Delete Artifact Registry repository if present
$arCheck = Invoke-Gcloud @("artifacts", "repositories", "describe", $ArRepo, "--location=$Region", "--project=$ProjectId", "--quiet")
if ($arCheck.ExitCode -eq 0) {
    # Delete Artifact Registry Docker repository
    Invoke-SafeDelete "Artifact Registry repo $ArRepo" @("artifacts", "repositories", "delete", $ArRepo, "--location=$Region", "--project=$ProjectId", "--quiet")
} else {
    Write-Host "Already absent (skipped): Artifact Registry repo $ArRepo"
}

# 5. Delete GCS objects and bucket if present
$gcsCheck = Invoke-Gcloud @("storage", "buckets", "describe", $BucketUrl, "--project=$ProjectId", "--quiet")
if ($gcsCheck.ExitCode -eq 0) {
    # Recursively delete all objects (and bucket) in Cloud Storage
    Invoke-SafeDelete "GCS objects & bucket $BucketUrl" @("storage", "rm", "--recursive", "$BucketUrl/", "--project=$ProjectId", "--quiet")
    $gcsStill = Invoke-Gcloud @("storage", "buckets", "describe", $BucketUrl, "--project=$ProjectId", "--quiet")
    if ($gcsStill.ExitCode -eq 0) {
        # Delete remaining empty GCS bucket if storage rm only cleared objects
        Invoke-SafeDelete "Empty GCS bucket $BucketUrl" @("storage", "buckets", "delete", $BucketUrl, "--project=$ProjectId", "--quiet")
    }
} else {
    Write-Host "Already absent (skipped): GCS bucket $BucketUrl"
}

# 6. Delete Firestore (default) database if present
$fsCheck = Invoke-Gcloud @("firestore", "databases", "describe", "--database=(default)", "--project=$ProjectId", "--quiet")
if ($fsCheck.ExitCode -eq 0) {
    # Delete Firestore (default) database
    Invoke-SafeDelete "Firestore database (default)" @("firestore", "databases", "delete", "--database=(default)", "--project=$ProjectId", "--quiet")
} else {
    Write-Host "Already absent (skipped): Firestore database (default)"
}

# 7. Delete ONLY project-created service accounts (NEVER delete 814813296602-compute@developer.gserviceaccount.com)
foreach ($saEmail in @($RunnerSaEmail, $BuilderSaEmail)) {
    $saCheck = Invoke-Gcloud @("iam", "service-accounts", "describe", $saEmail, "--project=$ProjectId", "--quiet")
    if ($saCheck.ExitCode -eq 0) {
        # Delete ClaimGuard NHCX custom service account
        Invoke-SafeDelete "Service account $saEmail" @("iam", "service-accounts", "delete", $saEmail, "--project=$ProjectId", "--quiet")
    } else {
        Write-Host "Already absent (skipped): Service account $saEmail"
    }
}

Write-Host "Teardown complete for ClaimGuard NHCX resources in $ProjectId."
