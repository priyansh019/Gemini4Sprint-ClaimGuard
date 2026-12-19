#!/usr/bin/env bash
set -euo pipefail

# Resolve script directory and repository root
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Resolve gcloud executable (PATH first, then Windows Cloud SDK default path for Git Bash)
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

# Pin ClaimGuard NHCX project and resource constants
PROJECT_ID="geminisprint26del-4661"
REGION="asia-south1"
BUCKET_NAME="claimguard-nhcx-geminisprint26del-4661"
AR_REPO="claimguard-nhcx"
RUNNER_SA_NAME="claimguard-runner"
BUILDER_SA_NAME="claimguard-builder"
RUNNER_SA_EMAIL="${RUNNER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
BUILDER_SA_EMAIL="${BUILDER_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
LIFECYCLE_FILE="${SCRIPT_DIR}/gcs-lifecycle.json"
PENDING_ADMIN_CMDS=()

# Configure active gcloud project and regional defaults
"${GCLOUD_BIN}" config set core/project "${PROJECT_ID}" --quiet
# Configure Cloud Run default region to asia-south1
"${GCLOUD_BIN}" config set run/region "${REGION}" --quiet
# Configure Artifact Registry default location to asia-south1
"${GCLOUD_BIN}" config set artifacts/location "${REGION}" --quiet

# Capture active authenticated account for IAM impersonation binding
ACTIVE_ACCOUNT="$("${GCLOUD_BIN}" config get-value core/account --quiet)"
echo "Active account: ${ACTIVE_ACCOUNT} | Project: ${PROJECT_ID} | Region: ${REGION}"

# Fetch enabled APIs once without mutating API state
ENABLED_APIS="$("${GCLOUD_BIN}" services list --enabled --project="${PROJECT_ID}" --format="value(config.name)" --quiet)"

# Verify required pre-enabled APIs are active
REQUIRED_APIS=(
  "aiplatform.googleapis.com"
  "run.googleapis.com"
  "artifactregistry.googleapis.com"
  "cloudbuild.googleapis.com"
  "firestore.googleapis.com"
  "secretmanager.googleapis.com"
  "iam.googleapis.com"
  "storage.googleapis.com"
  "logging.googleapis.com"
  "monitoring.googleapis.com"
  "cloudtrace.googleapis.com"
)
for api in "${REQUIRED_APIS[@]}"; do
  if printf '%s\n' "${ENABLED_APIS}" | grep -qx "${api}"; then
    echo "Verified enabled API: ${api}"
  else
    echo "WARNING: Expected pre-enabled API is not active: ${api}" >&2
  fi
done

# Verify restricted APIs remain disabled
for blocked_api in "orgpolicy.googleapis.com" "compute.googleapis.com"; do
  if printf '%s\n' "${ENABLED_APIS}" | grep -qx "${blocked_api}"; then
    echo "WARNING: Restricted API appears enabled: ${blocked_api}" >&2
  else
    echo "Verified disabled API: ${blocked_api}"
  fi
done

# Idempotently create the dedicated Cloud Run runtime service account
if "${GCLOUD_BIN}" iam service-accounts describe "${RUNNER_SA_EMAIL}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  echo "Service account already exists: ${RUNNER_SA_EMAIL}"
else
  # Create claimguard-runner least-privilege runtime service account
  "${GCLOUD_BIN}" iam service-accounts create "${RUNNER_SA_NAME}" \
    --project="${PROJECT_ID}" \
    --display-name="ClaimGuard NHCX Cloud Run Runtime SA" \
    --description="Least-privilege runtime identity for ClaimGuard NHCX Cloud Run service" \
    --quiet
fi

# Idempotently create the dedicated Cloud Build / deployer service account
if "${GCLOUD_BIN}" iam service-accounts describe "${BUILDER_SA_EMAIL}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  echo "Service account already exists: ${BUILDER_SA_EMAIL}"
else
  # Create claimguard-builder CI/CD deployer service account
  "${GCLOUD_BIN}" iam service-accounts create "${BUILDER_SA_NAME}" \
    --project="${PROJECT_ID}" \
    --display-name="ClaimGuard NHCX Build & Deploy SA" \
    --description="Least-privilege builder/deployer identity for ClaimGuard NHCX" \
    --quiet
fi

# Helper to apply project IAM bindings gracefully under sandbox restrictions
try_project_iam_binding() {
  local member="$1"
  local role="$2"
  local cmd="gcloud projects add-iam-policy-binding ${PROJECT_ID} --member=\"${member}\" --role=\"${role}\" --condition=None --quiet"
  set +e
  # Attempt project-level IAM binding
  "${GCLOUD_BIN}" projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="${member}" \
    --role="${role}" \
    --condition=None \
    --quiet >/dev/null 2>&1
  local rc=$?
  set -e
  if [ "${rc}" -ne 0 ]; then
    echo "NOTICE: Sandbox PERMISSION_DENIED for project IAM binding (${role} -> ${member}). Continuing setup."
    PENDING_ADMIN_CMDS+=("${cmd}")
  fi
}

# Grant minimal project-level IAM roles to claimguard-runner
RUNNER_ROLES=(
  "roles/aiplatform.user"
  "roles/datastore.user"
  "roles/logging.logWriter"
  "roles/monitoring.metricWriter"
  "roles/cloudtrace.agent"
)
for role in "${RUNNER_ROLES[@]}"; do
  try_project_iam_binding "serviceAccount:${RUNNER_SA_EMAIL}" "${role}"
done

# Grant minimal project-level IAM roles to claimguard-builder for Phase 5/6 deploys
BUILDER_ROLES=(
  "roles/artifactregistry.writer"
  "roles/run.admin"
  "roles/logging.logWriter"
  "roles/storage.objectUser"
)
for role in "${BUILDER_ROLES[@]}"; do
  try_project_iam_binding "serviceAccount:${BUILDER_SA_EMAIL}" "${role}"
done

# Allow claimguard-builder to deploy Cloud Run services as claimguard-runner
set +e
"${GCLOUD_BIN}" iam service-accounts add-iam-policy-binding "${RUNNER_SA_EMAIL}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:${BUILDER_SA_EMAIL}" \
  --role="roles/iam.serviceAccountUser" \
  --condition=None \
  --quiet >/dev/null 2>&1
SA_BIND_RC=$?
set -e
if [ "${SA_BIND_RC}" -ne 0 ]; then
  echo "NOTICE: Sandbox PERMISSION_DENIED for service-account IAM binding on ${RUNNER_SA_EMAIL} (builder)."
  PENDING_ADMIN_CMDS+=("gcloud iam service-accounts add-iam-policy-binding ${RUNNER_SA_EMAIL} --project=${PROJECT_ID} --member=\"serviceAccount:${BUILDER_SA_EMAIL}\" --role=\"roles/iam.serviceAccountUser\" --condition=None --quiet")
fi

# Allow active deploying principal to deploy Cloud Run services as claimguard-runner
if [ -n "${ACTIVE_ACCOUNT}" ]; then
  set +e
  # Attempt serviceAccountUser binding for active user account
  "${GCLOUD_BIN}" iam service-accounts add-iam-policy-binding "${RUNNER_SA_EMAIL}" \
    --project="${PROJECT_ID}" \
    --member="user:${ACTIVE_ACCOUNT}" \
    --role="roles/iam.serviceAccountUser" \
    --condition=None \
    --quiet >/dev/null 2>&1
  USER_SA_RC=$?
  set -e
  if [ "${USER_SA_RC}" -ne 0 ]; then
    echo "NOTICE: Sandbox PERMISSION_DENIED for service-account IAM binding on ${RUNNER_SA_EMAIL} (${ACTIVE_ACCOUNT})."
    PENDING_ADMIN_CMDS+=("gcloud iam service-accounts add-iam-policy-binding ${RUNNER_SA_EMAIL} --project=${PROJECT_ID} --member=\"user:${ACTIVE_ACCOUNT}\" --role=\"roles/iam.serviceAccountUser\" --condition=None --quiet")
  fi
fi

# Idempotently create the GCS bucket in asia-south1 with UBLA, PAP, soft delete, and 30d lifecycle
if "${GCLOUD_BIN}" storage buckets describe "gs://${BUCKET_NAME}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  echo "GCS bucket already exists: gs://${BUCKET_NAME}"
else
  # Create regional GCS bucket with secure-by-default flags and lifecycle rules
  "${GCLOUD_BIN}" storage buckets create "gs://${BUCKET_NAME}" \
    --project="${PROJECT_ID}" \
    --location="${REGION}" \
    --default-storage-class=STANDARD \
    --uniform-bucket-level-access \
    --public-access-prevention \
    --soft-delete-duration=7d \
    --lifecycle-file="${LIFECYCLE_FILE}" \
    --quiet
fi

# Apply resource labels on the GCS bucket via update (labels cannot be set on create)
"${GCLOUD_BIN}" storage buckets update "gs://${BUCKET_NAME}" \
  --project="${PROJECT_ID}" \
  --update-labels=app=claimguard-nhcx,env=sandbox \
  --quiet >/dev/null

# Grant claimguard-runner bucket-scoped object access on the ClaimGuard GCS bucket
set +e
"${GCLOUD_BIN}" storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:${RUNNER_SA_EMAIL}" \
  --role="roles/storage.objectUser" \
  --quiet >/dev/null 2>&1
BUCKET_IAM_RC=$?
set -e
if [ "${BUCKET_IAM_RC}" -ne 0 ]; then
  echo "NOTICE: Unable to bind bucket IAM for ${RUNNER_SA_EMAIL}."
  PENDING_ADMIN_CMDS+=("gcloud storage buckets add-iam-policy-binding gs://${BUCKET_NAME} --project=${PROJECT_ID} --member=\"serviceAccount:${RUNNER_SA_EMAIL}\" --role=\"roles/storage.objectUser\" --quiet")
fi

# Idempotently create the Artifact Registry Docker repository in asia-south1
if "${GCLOUD_BIN}" artifacts repositories describe "${AR_REPO}" --location="${REGION}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  echo "Artifact Registry repo already exists: ${AR_REPO}"
else
  # Create Docker repository for ClaimGuard NHCX container images
  "${GCLOUD_BIN}" artifacts repositories create "${AR_REPO}" \
    --project="${PROJECT_ID}" \
    --location="${REGION}" \
    --repository-format=docker \
    --description="ClaimGuard NHCX container images" \
    --quiet
fi

# Idempotently create the (default) Firestore Native database in asia-south1
if "${GCLOUD_BIN}" firestore databases describe --database="(default)" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  echo "Firestore database (default) already exists."
else
  # Provision Firestore Native mode database in asia-south1
  "${GCLOUD_BIN}" firestore databases create \
    --project="${PROJECT_ID}" \
    --database="(default)" \
    --location="${REGION}" \
    --type=firestore-native \
    --quiet
fi

# Attempt to create a $5/month budget alert at 50%/90%/100% with sandbox permission fallback
set +e
BILLING_ACCOUNT="$("${GCLOUD_BIN}" billing projects describe "${PROJECT_ID}" --format="value(billingAccountName)" --quiet 2>/dev/null)"
BILLING_EXIT=$?
set -e

if [ "${BILLING_EXIT}" -eq 0 ] && [ -n "${BILLING_ACCOUNT}" ]; then
  BILLING_ID="${BILLING_ACCOUNT##*/}"
  set +e
  # Check if budget already exists before creating
  EXISTING_BUDGET="$("${GCLOUD_BIN}" billing budgets list --billing-account="${BILLING_ID}" --filter="displayName:ClaimGuard-NHCX-5USD-Cap" --format="value(name)" --limit=1 --quiet 2>/dev/null)"
  LIST_EXIT=$?
  set -e
  if [ "${LIST_EXIT}" -eq 0 ] && [ -n "${EXISTING_BUDGET}" ]; then
    echo "Budget alert already exists: ${EXISTING_BUDGET}"
  else
    set +e
    # Create monthly $5 USD budget alert scoped to geminisprint26del-4661
    "${GCLOUD_BIN}" billing budgets create \
      --billing-account="${BILLING_ID}" \
      --display-name="ClaimGuard-NHCX-5USD-Cap" \
      --budget-amount="5USD" \
      --calendar-period=month \
      --filter-projects="projects/${PROJECT_ID}" \
      --threshold-rule=percent=0.50 \
      --threshold-rule=percent=0.90 \
      --threshold-rule=percent=1.00 \
      --quiet 2>/dev/null
    BUDGET_EXIT=$?
    set -e
    if [ "${BUDGET_EXIT}" -eq 0 ]; then
      echo "Created $5/month billing budget alert for ${PROJECT_ID}."
    else
      echo "NOTICE: Unable to create budget alert via CLI (sandbox PERMISSION_DENIED or Billing Budgets API restricted)."
      echo "Manual Console fallback: Billing -> Budgets & alerts -> Create budget -> Scope: ${PROJECT_ID} -> Amount: \$5.00 USD/month -> Thresholds: 50%, 90%, 100%."
    fi
  fi
else
  echo "NOTICE: Unable to read project billing account via CLI (sandbox restriction)."
  echo "Manual Console fallback: Billing -> Budgets & alerts -> Create budget -> Scope: ${PROJECT_ID} -> Amount: \$5.00 USD/month -> Thresholds: 50%, 90%, 100%."
fi

if [ "${#PENDING_ADMIN_CMDS[@]}" -gt 0 ]; then
  echo ""
  echo "=== Manual IAM Fallback Commands (Requires roles/resourcemanager.projectIamAdmin or roles/owner) ==="
  for c in "${PENDING_ADMIN_CMDS[@]}"; do
    echo "  $c"
  done
fi

# Verify provisioned service accounts
"${GCLOUD_BIN}" iam service-accounts list --project="${PROJECT_ID}" --filter="email:claimguard" --format="table(email,displayName)" --quiet
# Verify provisioned GCS bucket
"${GCLOUD_BIN}" storage buckets describe "gs://${BUCKET_NAME}" --project="${PROJECT_ID}" --format="json(name,location,storage_class,uniform_bucket_level_access,public_access_prevention,soft_delete_policy,lifecycle_config,labels)" --quiet
# Verify provisioned Artifact Registry repository
"${GCLOUD_BIN}" artifacts repositories describe "${AR_REPO}" --location="${REGION}" --project="${PROJECT_ID}" --format="json(name,format,mode)" --quiet
# Verify provisioned Firestore database
"${GCLOUD_BIN}" firestore databases list --project="${PROJECT_ID}" --format="table(name,locationId,type)" --quiet

echo "Phase 2 infrastructure setup complete."
