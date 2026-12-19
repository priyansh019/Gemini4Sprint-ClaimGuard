#!/usr/bin/env bash
set -euo pipefail

# Require explicit confirmation flag before deleting any GCP resources
if [ "${1:-}" != "--confirm-delete" ]; then
  echo "SAFETY GUARD: This script permanently deletes ClaimGuard NHCX resources in geminisprint26del-4661."
  echo "Usage: $0 --confirm-delete"
  echo ""
  echo "Resources targeted for deletion:"
  echo "  - Cloud Run service: claimguard-nhcx (asia-south1)"
  echo "  - Cloud Monitoring alert policies labeled app=claimguard-nhcx"
  echo "  - Secret Manager secret: claimguard-session-secret"
  echo "  - Artifact Registry repository: claimguard-nhcx (asia-south1)"
  echo "  - GCS bucket & objects: gs://claimguard-nhcx-geminisprint26del-4661"
  echo "  - Firestore database: (default)"
  echo "  - Project-created SAs ONLY: claimguard-runner, claimguard-builder"
  echo ""
  echo "NEVER deleted: 814813296602-compute@developer.gserviceaccount.com or the sandbox project."
  exit 1
fi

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

# Pin ClaimGuard NHCX constants
PROJECT_ID="geminisprint26del-4661"
REGION="asia-south1"
SERVICE_NAME="claimguard-nhcx"
AR_REPO="claimguard-nhcx"
BUCKET_URL="gs://claimguard-nhcx-geminisprint26del-4661"
SECRET_NAME="claimguard-session-secret"
RUNNER_SA_EMAIL="claimguard-runner@${PROJECT_ID}.iam.gserviceaccount.com"
BUILDER_SA_EMAIL="claimguard-builder@${PROJECT_ID}.iam.gserviceaccount.com"

run_safe_delete() {
  local label="$1"
  shift
  set +e
  local out
  out="$("${GCLOUD_BIN}" "$@" 2>&1)"
  local rc=$?
  set -e
  if [ "${rc}" -eq 0 ]; then
    echo "Deleted: ${label}"
  elif printf '%s\n' "${out}" | grep -qiE "NOT_FOUND|not found|does not exist|404"; then
    echo "Already absent (skipped): ${label}"
  elif printf '%s\n' "${out}" | grep -qiE "PERMISSION_DENIED|not authorized"; then
    echo "WARNING: PERMISSION_DENIED deleting ${label} — delete manually in Cloud Console."
  else
    echo "WARNING: Unexpected issue deleting ${label}: ${out}" >&2
  fi
}

# 1. Delete Cloud Run service if present
if "${GCLOUD_BIN}" run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  # Delete ClaimGuard NHCX Cloud Run service
  run_safe_delete "Cloud Run service ${SERVICE_NAME}" \
    run services delete "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet
else
  echo "Already absent (skipped): Cloud Run service ${SERVICE_NAME}"
fi

# 2. List and delete Cloud Monitoring alert policies tagged app=claimguard-nhcx
set +e
POLICY_NAMES="$("${GCLOUD_BIN}" monitoring policies list \
  --project="${PROJECT_ID}" \
  --filter='userLabels.app="claimguard-nhcx"' \
  --format="value(name)" \
  --quiet 2>/dev/null)"
set -e
if [ -n "${POLICY_NAMES}" ]; then
  while IFS= read -r policy_name; do
    [ -z "${policy_name}" ] && continue
    # Delete ClaimGuard NHCX Cloud Monitoring alert policy
    run_safe_delete "Monitoring policy ${policy_name}" \
      monitoring policies delete "${policy_name}" --project="${PROJECT_ID}" --quiet
  done <<< "${POLICY_NAMES}"
else
  echo "No tagged Cloud Monitoring alert policies found."
fi

# 3. Delete Secret Manager secret if present
if "${GCLOUD_BIN}" secrets describe "${SECRET_NAME}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  # Delete Secret Manager session secret
  run_safe_delete "Secret ${SECRET_NAME}" \
    secrets delete "${SECRET_NAME}" --project="${PROJECT_ID}" --quiet
else
  echo "Already absent (skipped): Secret ${SECRET_NAME}"
fi

# 4. Delete Artifact Registry repository if present
if "${GCLOUD_BIN}" artifacts repositories describe "${AR_REPO}" --location="${REGION}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  # Delete Artifact Registry Docker repository
  run_safe_delete "Artifact Registry repo ${AR_REPO}" \
    artifacts repositories delete "${AR_REPO}" --location="${REGION}" --project="${PROJECT_ID}" --quiet
else
  echo "Already absent (skipped): Artifact Registry repo ${AR_REPO}"
fi

# 5. Delete GCS objects and bucket if present
if "${GCLOUD_BIN}" storage buckets describe "${BUCKET_URL}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  # Recursively delete all objects (and bucket) in Cloud Storage
  run_safe_delete "GCS objects & bucket ${BUCKET_URL}" \
    storage rm --recursive "${BUCKET_URL}/" --project="${PROJECT_ID}" --quiet
  if "${GCLOUD_BIN}" storage buckets describe "${BUCKET_URL}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
    # Delete remaining empty GCS bucket if storage rm only cleared objects
    run_safe_delete "Empty GCS bucket ${BUCKET_URL}" \
      storage buckets delete "${BUCKET_URL}" --project="${PROJECT_ID}" --quiet
  fi
else
  echo "Already absent (skipped): GCS bucket ${BUCKET_URL}"
fi

# 6. Delete Firestore (default) database if present
if "${GCLOUD_BIN}" firestore databases describe --database="(default)" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  # Delete Firestore (default) database
  run_safe_delete "Firestore database (default)" \
    firestore databases delete --database="(default)" --project="${PROJECT_ID}" --quiet
else
  echo "Already absent (skipped): Firestore database (default)"
fi

# 7. Delete ONLY project-created service accounts (NEVER delete 814813296602-compute@developer.gserviceaccount.com)
for sa_email in "${RUNNER_SA_EMAIL}" "${BUILDER_SA_EMAIL}"; do
  if "${GCLOUD_BIN}" iam service-accounts describe "${sa_email}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
    # Delete ClaimGuard NHCX custom service account
    run_safe_delete "Service account ${sa_email}" \
      iam service-accounts delete "${sa_email}" --project="${PROJECT_ID}" --quiet
  else
    echo "Already absent (skipped): Service account ${sa_email}"
  fi
done

echo "Teardown complete for ClaimGuard NHCX resources in ${PROJECT_ID}."
