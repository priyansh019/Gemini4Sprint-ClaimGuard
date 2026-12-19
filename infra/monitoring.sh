#!/usr/bin/env bash
set -euo pipefail

# Resolve script directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Resolve gcloud executable (PATH first, then Windows Cloud SDK default path)
if command -v gcloud >/dev/null 2>&1; then
  GCLOUD_BIN="gcloud"
elif [ -n "${LOCALAPPDATA:-}" ] && [ -x "${LOCALAPPDATA}/Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd" ]; then
  GCLOUD_BIN="${LOCALAPPDATA}/Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd"
elif [ -n "${USERPROFILE:-}" ] && [ -x "${USERPROFILE}/AppData/Local/Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd" ]; then
  GCLOUD_BIN="${USERPROFILE}/AppData/Local/Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd"
else
  echo "ERROR: gcloud CLI not found in PATH or standard Windows Cloud SDK location." >&2
  exit 1
fi

# Pin project and observability constants
PROJECT_ID="geminisprint26del-4661"
REGION="asia-south1"
SERVICE_NAME="claimguard-nhcx"
NOTIFICATION_CHANNELS=""

# Parse optional --notification-channels argument
while [ "$#" -gt 0 ]; do
  case "$1" in
    --notification-channels=*)
      NOTIFICATION_CHANNELS="${1#*=}"
      shift
      ;;
    --notification-channels)
      NOTIFICATION_CHANNELS="${2:-}"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      echo "Usage: $0 [--notification-channels=projects/.../notificationChannels/...]" >&2
      exit 1
      ;;
  esac
done

POLICY_FILES=(
  "${SCRIPT_DIR}/alert-policy-5xx.json"
  "${SCRIPT_DIR}/alert-policy-latency.json"
)
POLICY_DISPLAY_NAMES=(
  "[Cloud Run] ClaimGuard NHCX - High 5xx Error Rate"
  "[Cloud Run] ClaimGuard NHCX - High P95 Request Latency (>45s)"
)

print_console_fallback() {
  echo ""
  echo "=== MANUAL CLOUD CONSOLE MONITORING FALLBACK ==="
  echo "1. Open Google Cloud Console -> Monitoring -> Alerting -> Create Policy (project: ${PROJECT_ID})."
  echo "2. Choose PromQL query editor and create two policies from:"
  echo "   - ${SCRIPT_DIR}/alert-policy-5xx.json"
  echo "   - ${SCRIPT_DIR}/alert-policy-latency.json"
  echo "3. Attach an Email / Slack / PagerDuty notification channel and save."
}

# List existing alerting policies in project to enforce idempotency
set +e
EXISTING_POLICIES="$("${GCLOUD_BIN}" monitoring policies list \
  --project="${PROJECT_ID}" \
  --format="value(displayName)" \
  --quiet 2>&1)"
LIST_RC=$?
set -e

if [ "${LIST_RC}" -ne 0 ]; then
  if printf '%s\n' "${EXISTING_POLICIES}" | grep -qiE "PERMISSION_DENIED|does not have permission|not authorized"; then
    echo "WARNING: Sandbox PERMISSION_DENIED listing Cloud Monitoring policies."
    print_console_fallback
  else
    echo "ERROR: Failed to list monitoring policies: ${EXISTING_POLICIES}" >&2
    exit 1
  fi
else
  # Idempotently create each Cloud Run alert policy from its JSON definition
  for idx in "${!POLICY_FILES[@]}"; do
    POLICY_FILE="${POLICY_FILES[${idx}]}"
    DISPLAY_NAME="${POLICY_DISPLAY_NAMES[${idx}]}"
    if printf '%s\n' "${EXISTING_POLICIES}" | grep -Fxq "${DISPLAY_NAME}"; then
      echo "Alert policy already exists: ${DISPLAY_NAME}"
      continue
    fi

    CREATE_ARGS=(
      monitoring policies create
      "--project=${PROJECT_ID}"
      "--policy-from-file=${POLICY_FILE}"
      "--quiet"
    )
    if [ -n "${NOTIFICATION_CHANNELS}" ]; then
      CREATE_ARGS+=("--notification-channels=${NOTIFICATION_CHANNELS}")
    fi

    # Create Cloud Monitoring alert policy
    set +e
    CREATE_OUT="$("${GCLOUD_BIN}" "${CREATE_ARGS[@]}" 2>&1)"
    CREATE_RC=$?
    set -e

    if [ "${CREATE_RC}" -eq 0 ]; then
      echo "Created alert policy: ${DISPLAY_NAME}"
    elif printf '%s\n' "${CREATE_OUT}" | grep -qiE "PERMISSION_DENIED|does not have permission|not authorized"; then
      echo "WARNING: Sandbox PERMISSION_DENIED creating alert policy '${DISPLAY_NAME}'."
      print_console_fallback
    else
      echo "ERROR: Failed creating alert policy '${DISPLAY_NAME}': ${CREATE_OUT}" >&2
      exit 1
    fi
  done
fi

if [ -z "${NOTIFICATION_CHANNELS}" ]; then
  echo ""
  echo "NOTE: No notification channels are attached to these alert policies."
  echo "      Attach a channel in Cloud Console -> Monitoring -> Notification Channels"
  echo "      or re-run with --notification-channels=<CHANNEL_RESOURCE_NAME>."
fi

echo ""
echo "=== Live Cloud Run Structured Log Sample (${SERVICE_NAME} / ${REGION}) ==="
# Read recent bounded structured Cloud Run logs to verify JSON logging output
"${GCLOUD_BIN}" logging read \
  "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\"" \
  --project="${PROJECT_ID}" \
  --freshness=24h \
  --limit=10 \
  --format="table(timestamp,severity,jsonPayload.logger,jsonPayload.message,httpRequest.status)" \
  --quiet
