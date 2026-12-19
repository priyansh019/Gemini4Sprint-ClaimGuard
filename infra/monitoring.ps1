param(
    [string]$NotificationChannels = ""
)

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

# Pin project and observability constants
$ProjectId = "geminisprint26del-4661"
$Region = "asia-south1"
$ServiceName = "claimguard-nhcx"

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

function Show-ConsoleFallback {
    Write-Host ""
    Write-Host "=== MANUAL CLOUD CONSOLE MONITORING FALLBACK ===" -ForegroundColor Yellow
    Write-Host "1. Open Google Cloud Console -> Monitoring -> Alerting -> Create Policy (project: $ProjectId)."
    Write-Host "2. Choose PromQL query editor and create two policies from:"
    Write-Host "   - $(Join-Path $ScriptDir 'alert-policy-5xx.json')"
    Write-Host "   - $(Join-Path $ScriptDir 'alert-policy-latency.json')"
    Write-Host "3. Attach an Email / Slack / PagerDuty notification channel and save."
}

$Policies = @(
    @{
        File        = (Join-Path $ScriptDir "alert-policy-5xx.json")
        DisplayName = "[Cloud Run] ClaimGuard NHCX - High 5xx Error Rate"
    },
    @{
        File        = (Join-Path $ScriptDir "alert-policy-latency.json")
        DisplayName = "[Cloud Run] ClaimGuard NHCX - High P95 Request Latency (>45s)"
    }
)

# List existing alerting policies in project to enforce idempotency
$listRes = Invoke-Gcloud @("monitoring", "policies", "list", "--project=$ProjectId", "--format=value(displayName)", "--quiet")
if ($listRes.ExitCode -ne 0) {
    if ($listRes.Output -match "PERMISSION_DENIED|does not have permission|not authorized") {
        Write-Warning "Sandbox PERMISSION_DENIED listing Cloud Monitoring policies."
        Show-ConsoleFallback
    } else {
        Write-Error "Failed to list monitoring policies: $($listRes.Output)"
        exit 1
    }
} else {
    $ExistingNames = @($listRes.Output -split "`r?`n" | Where-Object { $_ -ne "" })

    foreach ($p in $Policies) {
        if ($ExistingNames -contains $p.DisplayName) {
            Write-Host "Alert policy already exists: $($p.DisplayName)"
            continue
        }

        $createArgs = @(
            "monitoring", "policies", "create",
            "--project=$ProjectId",
            "--policy-from-file=$($p.File)",
            "--quiet"
        )
        if (-not [string]::IsNullOrWhiteSpace($NotificationChannels)) {
            $createArgs += "--notification-channels=$NotificationChannels"
        }

        # Create Cloud Monitoring alert policy from JSON definition
        $createRes = Invoke-Gcloud $createArgs
        if ($createRes.ExitCode -eq 0) {
            Write-Host "Created alert policy: $($p.DisplayName)"
        } elseif ($createRes.Output -match "PERMISSION_DENIED|does not have permission|not authorized") {
            Write-Warning "Sandbox PERMISSION_DENIED creating alert policy '$($p.DisplayName)'."
            Show-ConsoleFallback
        } else {
            Write-Error "Failed creating alert policy '$($p.DisplayName)': $($createRes.Output)"
            exit 1
        }
    }
}

if ([string]::IsNullOrWhiteSpace($NotificationChannels)) {
    Write-Host ""
    Write-Host "NOTE: No notification channels are attached to these alert policies." -ForegroundColor Cyan
    Write-Host "      Attach a channel in Cloud Console -> Monitoring -> Notification Channels"
    Write-Host "      or re-run with -NotificationChannels <CHANNEL_RESOURCE_NAME>."
}

Write-Host ""
Write-Host "=== Live Cloud Run Structured Log Sample ($ServiceName / $Region) ==="
# Read recent bounded structured Cloud Run logs to verify JSON logging output
$logRes = Invoke-Gcloud @(
    "logging", "read",
    "resource.type=`"cloud_run_revision`" AND resource.labels.service_name=`"$ServiceName`"",
    "--project=$ProjectId",
    "--freshness=24h",
    "--limit=10",
    "--format=table(timestamp,severity,jsonPayload.logger,jsonPayload.message,httpRequest.status)",
    "--quiet"
)
if ($logRes.ExitCode -eq 0) {
    Write-Host $logRes.Output
} else {
    Write-Warning "Could not read Cloud Run logs: $($logRes.Output)"
}
