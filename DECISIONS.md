# ClaimGuard NHCX — Architectural & Sandbox Trade-Off Decisions (`DECISIONS.md`)

This document records the core engineering, Google Cloud, security, and sandbox trade-offs made while building and deploying **ClaimGuard NHCX** on project `geminisprint26del-4661`.

---

## ADR-01 — Typed `google-genai` 3-Agent Orchestrator vs. Full Google ADK

- **Context:** ClaimGuard NHCX runs a fixed, inspectable pipeline (`Pre-Check -> Agent 1 Extractor -> Agent 2 Mapper -> FHIR Builder -> Layer-1 Validator -> Agent 3 TPA Auditor`) on a single scale-to-zero Cloud Run container (`1Gi`, `1 vCPU`, `min-instances=0`).
- **Decision:** Implemented a **typed `google-genai` 3-agent orchestrator** ([`app/services/agents.py`](file:///d:/Gemini4Sprint/app/services/agents.py) + [`app/services/pipeline.py`](file:///d:/Gemini4Sprint/app/services/pipeline.py)) backed by strict Pydantic v2 response schemas ([`app/models.py`](file:///d:/Gemini4Sprint/app/models.py)) and pure-Python deterministic guardrails, rather than pulling in the full Google ADK runtime.
- **Alternatives Considered:** Google ADK multi-agent runner (`google-adk`).
- **Consequences & Verification:**
  - Sub-second container cold starts on Cloud Run (`python:3.12-slim`) with minimal dependency surface.
  - Direct capture of Gemini `ThinkingConfig(thinking_level=LOW, include_thoughts=True)` sanitized thought summaries, token counts, and per-stage latency into the 3-tab Judge Reasoning Trace UI.
  - Deterministic Python retains absolute authority between LLM stages (never allowing an LLM to rewrite FHIR structures, `Decimal` totals, or weighted scores).

---

## ADR-02 — Dual-Model & Endpoint Split (`gemini-3.8-flash@global` + `gemini-3.5-flash-lite@asia-south1`)

- **Context:** Live model probing ([`scripts/probe_gemini_models.py`](file:///d:/Gemini4Sprint/scripts/probe_gemini_models.py)) in `geminisprint26del-4661` showed `gemini-3.8-flash` and `gemini-4-hydrogen` return `404` on `asia-south1`, while `gemini-3.8-flash` works cleanly on Vertex AI `location="global"` (vision + Pydantic structured outputs + `ThinkingConfig`), and `gemini-3.5-flash-lite` works on both `asia-south1` and `global`.
- **Decision:** Keep all stateful infrastructure (Cloud Run, Firestore Native, Cloud Storage, Artifact Registry) in **`asia-south1`**, route multimodal extraction & adversarial adjudication (**Agent 1 & Agent 3**) to **`gemini-3.8-flash` (`global`)**, and route deterministic lookup disambiguation (**Agent 2**) to **`gemini-3.5-flash-lite` (`asia-south1`)**. Use Vertex AI ADC (`enterprise=True` / `vertexai=True`) with optional `GEMINI_API_KEY` fallback only if Vertex fails.
- **Alternatives Considered:** Running only `gemini-3.5-flash-lite` in `asia-south1` (weaker handwriting extraction & reasoning traces) or pinning deprecated 2.0/2.5 model IDs (rejected).
- **Consequences & Verification:** Verified `16/16` live eval cases passing (100% recall, `$0.0119` avg cost/audit) and `25.9s` live Cloud Run Case 1 audit latency.

---

## ADR-03 — Layer-1 Pure-Python NHCX FHIR R4 Validator ON (`$0`) vs. Layer-2 Cloud Healthcare API OFF by Default

- **Context:** ABDM NHCX payloads require strict NRCeS/FHIR R4 invariants (`Bundle.type="collection"`, `+05:30` IST timestamps, `urn:uuid:` internal references, valid `Claim.use` enum, 1-based `Claim.item` sequences, single-pass base64 attachments, and exact bill arithmetic). Cloud Healthcare API features like Consent Policies (`$50/mo`) or Healthcare Data Engine (`$38/GiB`) would immediately violate the `<$5/month` budget cap.
- **Decision:** Ship **Layer 1** ([`app/services/fhir_builder.py`](file:///d:/Gemini4Sprint/app/services/fhir_builder.py) + [`app/services/fhir_validator.py`](file:///d:/Gemini4Sprint/app/services/fhir_validator.py)) as mandatory, `$0`, always-on pure Python + `Decimal` arithmetic. Keep **Layer 2** (`ENABLE_HEALTHCARE_API_LAYER2=false`) disabled by default.
- **Alternatives Considered:** Always-on Cloud Healthcare API FHIR store (adds provisioning complexity, cost risk, and external latency).
- **Consequences & Verification:** 100% deterministic offline + online validation verified by `pytest` and all 16 live eval cases (`$0` validation overhead).

---

## ADR-04 — Per-Part `media_resolution` & Compact JSON Optimization

- **Context:** Sending all PDF and image parts at default/high resolution inflated input tokens and pushed multimodal audit latency over 35s.
- **Decision:** Apply per-part `types.Part.from_bytes(..., media_resolution=...)` in [`app/services/agents.py`](file:///d:/Gemini4Sprint/app/services/agents.py): `MEDIA_RESOLUTION_HIGH` strictly for handwritten/image slots (`case_sheet`, `vitals_chart`, `image/*`), and `MEDIA_RESOLUTION_MEDIUM` for typed/scanned PDFs (`lab_report`, `itemized_bill`, `discharge_summary`). Pass compact `json.dumps(..., separators=(",", ":"))` context between stages. Also preserve raw `exact_quote` regex cross-checking in `fhir_validator.py` so Agent 1 cannot silently smooth over printed grand-total mismatches (e.g., Case 3 `Rs. 2,58,000` vs `Rs. 2,67,500`).
- **Consequences & Verification:** Reduced live end-to-end eval average latency to **29.6s** (Cloud Run Case 1 live: **25.9s**) and per-audit cost to **~$0.012** while retaining 100% clinical recall and Case 3 mismatch detection.

---

## ADR-05 — Cloud Run Google Front End (GFE) Reserved `z`-Suffix Paths (`/healthz`, `/livez`, `/readyz` vs. `/health`)

- **Context:** During Phase 5 live verification on `https://claimguard-nhcx-814813296602.asia-south1.run.app`, external HTTP `GET /healthz` returned a **Google Front End (GFE) 404 HTML page** before ever reaching Uvicorn, whereas `GET /readyz`, `GET /`, and `GET /api/claims` succeeded with `200 OK`.
- **Decision:** Keep `@app.get("/healthz")` for internal/Kubernetes-style probes and add **`@app.get("/health")` and `@app.get("/livez")`** aliases on the same handler in [`app/main.py`](file:///d:/Gemini4Sprint/app/main.py#L78-L82). Document `/health` and `/readyz` as the public unauthenticated health endpoints.
- **Consequences & Verification:** External unauthenticated checks on `/health` and `/readyz` both return `200 OK` on Revision `claimguard-nhcx-00002-zsx`.

---

## ADR-06 — Windows Smart App Control `cygrpc` DLL Block & Firestore v1 REST Fallback vs. Cloud Run Native gRPC

- **Context:** Local development on Windows 11 with Application Control blocked `grpc._cython.cygrpc` native extension loading for `google-cloud-firestore` in local scripts, whereas Linux containers (`python:3.12-slim`) load `cygrpc` cleanly.
- **Decision:** In [`app/services/storage.py`](file:///d:/Gemini4Sprint/app/services/storage.py), wrap `from google.cloud import firestore` in `try/except ImportError` and transparently fall back to an ADC-authenticated Firestore v1 REST adapter (`AuthorizedSession`) locally, while keeping `InMemoryRepository` for isolated `pytest` unit/API runs. Also use `filter=FieldFilter(...)` on native Firestore queries to avoid positional-argument deprecation warnings.
- **Consequences & Verification:** Same application codebase runs seamlessly on locked-down Windows workstations (`ok (rest)`) and in Linux Cloud Run (`ok (grpc)` verified on `/readyz`), with zero live cloud mutation during `pytest` (`14/14` passing in `0.59s`).

---

## ADR-07 — Sandbox Runtime Service Account vs. Least-Privilege `claimguard-runner`

- **Context:** Both `claimguard-runner@geminisprint26del-4661.iam.gserviceaccount.com` and `claimguard-builder@geminisprint26del-4661.iam.gserviceaccount.com` were created during Phase 2, and resource-level IAM (`roles/storage.objectUser` on GCS bucket and `roles/secretmanager.secretAccessor` on `claimguard-session-secret`) succeeded. However, the sandbox operator account (`devstar4661@gcplab.me`) lacks `roles/resourcemanager.projectIamAdmin` and `roles/iam.serviceAccountAdmin`, causing `gcloud projects add-iam-policy-binding` and `gcloud iam service-accounts add-iam-policy-binding` to return `PERMISSION_DENIED`.
- **Decision:** Deploy the sandbox MVP on Cloud Run using the pre-existing `814813296602-compute@developer.gserviceaccount.com` runtime identity (which already carries Vertex AI + Firestore permissions in the sandbox and was granted resource-level GCS & Secret Manager access), and parameterize `_SERVICE_ACCOUNT` in [`cloudbuild.yaml`](file:///d:/Gemini4Sprint/cloudbuild.yaml). Keep `claimguard-runner` provisioned and ready with bucket/secret IAM pre-bound.
- **Production Switch Command (for Project IAM Admin):**
  ```bash
  # 1. Grant project-level least-privilege roles to claimguard-runner
  for role in roles/aiplatform.user roles/datastore.user roles/logging.logWriter roles/cloudtrace.agent; do
    gcloud projects add-iam-policy-binding geminisprint26del-4661 \
      --member="serviceAccount:claimguard-runner@geminisprint26del-4661.iam.gserviceaccount.com" \
      --role="${role}" --quiet
  done

  # 2. Allow deployer identity to act as claimguard-runner
  gcloud iam service-accounts add-iam-policy-binding \
    claimguard-runner@geminisprint26del-4661.iam.gserviceaccount.com \
    --project=geminisprint26del-4661 \
    --member="user:devstar4661@gcplab.me" \
    --role="roles/iam.serviceAccountUser" --quiet

  # 3. Switch live Cloud Run service to claimguard-runner
  gcloud run services update claimguard-nhcx \
    --region=asia-south1 \
    --project=geminisprint26del-4661 \
    --service-account=claimguard-runner@geminisprint26del-4661.iam.gserviceaccount.com \
    --quiet
  ```

---

## ADR-08 — Signed HTTP-Only Cookie `AuthProvider` vs. Firebase Auth

- **Context:** Hackathon judges need instant 1-click switching across **Billing Desk**, **Duty Doctor**, and **Admin/Auditor** personas without provisioning external IdP users or failing Firebase App Hosting sandbox checks.
- **Decision:** Implement an HMAC-SHA256 signed HTTP-only session cookie behind a clean `AuthProvider` interface (`SignedCookieAuthProvider` in [`app/services/security.py`](file:///d:/Gemini4Sprint/app/services/security.py)), backed by Secret Manager `claimguard-session-secret` in Cloud Run.
- **Consequences & Verification:** Zero-friction judging while isolating all route handlers behind `AuthProvider.get_current_user()`, allowing drop-in Firebase Auth / Google Identity Platform replacement without changing route logic.

---

## ADR-09 — Untrusted-Input Delimiters, Deterministic Math/Scoring Authority & PII Redaction Shield

- **Context:** Hospital bills and bedside notes are untrusted multimodal inputs that can contain adversarial prompt-injection text (verified via Case 4 `CG-DEMO-004` and 4 distinct eval injection vectors `E13`–`E16`) as well as Indian PII patterns (Aadhaar-like 12-digit numbers, PAN, mobile numbers, emails, ABHA IDs).
- **Decision:**
  1. Pre-scan uploaded text and printable ASCII byte streams deterministically (`scan_prompt_injection`), wrap inputs inside strict structural delimiters (`wrap_untrusted_document`), and surface `SECURITY_ALERT` in Reasoning Trace & Audit Log ([`app/services/security.py`](file:///d:/Gemini4Sprint/app/services/security.py), [`app/services/agents.py`](file:///d:/Gemini4Sprint/app/services/agents.py)).
  2. Mask sensitive patterns (`redact_pii`) before logging, storing thought summaries, or writing audit trails.
  3. Compute all line-item sums, bill mismatches, deductions, and Readiness Scores strictly in deterministic Python (`Decimal` + [`app/services/rules_engine.py`](file:///d:/Gemini4Sprint/app/services/rules_engine.py)).
- **Consequences & Verification:** `0/4` prompt-injection bypasses in `eval_suite.py` and `0` fabricated clinical facts (`E12` unreadable handwriting properly flagged `unreadable`).

---

## ADR-10 — Single-Container Scale-to-Zero Cloud Run FinOps & Observability Architecture

- **Context:** Hard `<$5/month` budget cap with zero idle cost, fast judge responsiveness, and production-grade telemetry.
- **Decision:** Deploy a single non-root FastAPI + Jinja2/Tailwind/Alpine container (`min-instances=0`, `max-instances=2`, `1Gi`, `1 vCPU`, `120s`, `--no-invoker-iam-check`), structured JSON logging via `JsonLogFormatter`, and PromQL Cloud Monitoring alerts (`5xx` > 5% and `P95 latency` > 45s in [`infra/alert-policy-5xx.json`](file:///d:/Gemini4Sprint/infra/alert-policy-5xx.json) and [`infra/alert-policy-latency.json`](file:///d:/Gemini4Sprint/infra/alert-policy-latency.json)).
- **Consequences & Verification:** Zero CORS issues, `$0.00` idle cost, `~$0.37` total verified spend across Phases 2–5, and bounded `gcloud logging read` visibility. *(Note: `billingbudgets.googleapis.com` is `SERVICE_DISABLED` in the sandbox, so budget alerts are documented for manual Cloud Console configuration).*
