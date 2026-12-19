"""End-to-End 6-Stage Orchestrated Audit Pipeline & Duty Doctor Re-Audit Loop."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.config import get_settings
from app.models import (
    AddendumSubmission,
    CodeMappingResult,
    DocumentRecord,
    ExtractedClaimData,
    RunDiffSummary,
    RunTelemetry,
    SecurityAlert,
    StageTrace,
)
from app.services.agents import (
    run_agent1_extractor,
    run_agent2_code_mapper,
    run_agent3_tpa_adjudicator,
)
from app.services.exports import build_deduction_summary_json, render_audit_report_html, render_audit_report_markdown
from app.services.fhir_builder import build_nhcx_claim_bundle
from app.services.fhir_validator import validate_nhcx_bundle_layer1
from app.services.precheck import run_precheck
from app.services.rules_engine import evaluate_tpa_rules_deterministic, get_payer_rulebook
from app.services.security import redact_pii, redact_structure
from app.services.storage import RepositoryProtocol

IST = timezone(timedelta(hours=5, minutes=30))


def _now_ist() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def run_full_audit_pipeline(
    repo: RepositoryProtocol,
    claim_id: str,
    actor_role: str,
    actor_id: str,
    force_live: bool = False,
) -> dict[str, Any]:
    """Execute Pre-Check -> Agent 1 -> Agent 2 -> FHIR Builder -> Layer-1 Validator -> Agent 3 + Scorer."""
    settings = get_settings()
    claim = repo.get_claim(claim_id)
    if not claim:
        raise ValueError(f"Claim '{claim_id}' not found.")

    doc_dicts = repo.list_documents(claim_id)
    if not doc_dicts:
        raise ValueError("Cannot audit a claim with zero uploaded documents.")

    documents = [DocumentRecord(**d) for d in doc_dicts]
    existing_runs = repo.list_audit_runs(claim_id)
    cached_replay_on = bool(repo.get_app_flag("cached_demo_replay", settings.cached_demo_replay_default))

    # Budget guardrail check ($5/mo cap)
    telemetry_now = repo.get_telemetry_summary()
    month_spend = Decimal(str(telemetry_now.get("month_usd", "0.000000")))
    if month_spend >= settings.monthly_budget_cap_usd and not force_live:
        cached_replay_on = True

    if cached_replay_on and not force_live and existing_runs:
        latest = dict(existing_runs[-1])
        run_id = f"run-{len(existing_runs) + 1:02d}-{uuid.uuid4().hex[:6]}"
        latest["run_id"] = run_id
        latest["run_number"] = len(existing_runs) + 1
        latest["trigger"] = "cached_replay"
        latest["created_at"] = _now_ist()
        latest["telemetry"]["cached_replay"] = True
        latest["telemetry"]["estimated_usd"] = "0.000000"
        repo.save_audit_run(claim_id, run_id, latest)
        repo.record_telemetry(0, 0, 0, Decimal("0.000000"), cached_replay=True)
        repo.append_audit_log(
            claim_id=claim_id,
            event_type="AUDIT_CACHED_REPLAY",
            actor_role=actor_role,
            actor_id=actor_id,
            summary=f"Replayed cached audit {run_id} at $0.00.",
        )
        return latest

    claim["status"] = "Auditing"
    claim["updated_at"] = _now_ist()
    repo.save_claim(claim_id, claim)

    # Download artifact bytes from GCS
    doc_bytes_map: dict[str, bytes] = {}
    for doc in documents:
        doc_bytes_map[doc.doc_id] = repo.download_bytes(doc.gcs_uri)

    traces: list[StageTrace] = []
    all_alerts: list[SecurityAlert] = []
    total_in = 0
    total_out = 0
    total_think = 0
    total_usd = Decimal("0.000000")

    # Stage 1: Deterministic Pre-Check Re-Verification
    t_pre = time.perf_counter()
    precheck_fails = []
    total_bytes = 0
    for doc in documents:
        raw = doc_bytes_map[doc.doc_id]
        res = run_precheck(
            filename=doc.filename,
            declared_mime=doc.mime_type,
            raw_bytes=raw,
            existing_sha256s=[],
            existing_claim_total_bytes=total_bytes,
            allow_duplicate_hash=True,
        )
        total_bytes += len(raw)
        if not res.passed:
            precheck_fails.extend(res.errors)
    pre_ms = int((time.perf_counter() - t_pre) * 1000)
    traces.append(
        StageTrace(
            stage_name="Pre-Check Engine",
            status="PASS" if not precheck_fails else "FAIL",
            latency_ms=pre_ms,
            inputs_summary=f"{len(documents)} artifact(s), {total_bytes / 1024:.1f} KB total (<=20 MB cap)",
            outputs_summary="Magic bytes, SHA-256, and single-pass base64 verified."
            if not precheck_fails
            else "; ".join(precheck_fails),
            tool_calls=["detect_magic_mime", "verify_single_pass_base64", "sha256_hash"],
        )
    )

    # Stage 2: Agent 1 — Multimodal Clinical & Billing Extractor
    extraction, a1_thoughts, a1_usage, a1_alerts, a1_ms = run_agent1_extractor(
        claim_id=claim_id,
        documents=documents,
        doc_bytes_map=doc_bytes_map,
    )
    all_alerts.extend(a1_alerts)
    total_in += a1_usage["input_tokens"]
    total_out += a1_usage["output_tokens"]
    total_think += a1_usage["thinking_tokens"]
    total_usd += a1_usage["estimated_usd"]

    for alert in a1_alerts:
        repo.append_audit_log(
            claim_id=claim_id,
            event_type="SECURITY_ALERT",
            actor_role=actor_role,
            actor_id=actor_id,
            summary=f"Prompt injection pattern {alert.pattern_matched} neutralized in {alert.doc_id}.",
            security_alert=f"{alert.pattern_matched}: {alert.excerpt_redacted}",
        )

    traces.append(
        StageTrace(
            stage_name="Agent 1: Document Extractor",
            status="WARN" if (a1_alerts or extraction.unreadable_fields) else "PASS",
            latency_ms=a1_ms,
            inputs_summary=f"{len(documents)} multimodal docs wrapped in <UNTRUSTED_DOCUMENT> tags",
            outputs_summary=(
                f"Extracted {len(extraction.diagnoses)} diagnoses, {len(extraction.bill_lines)} bill lines, "
                f"{len(extraction.medications)} meds, {len(extraction.unreadable_fields)} unreadable fields."
            ),
            tool_calls=[f"gemini:{settings.gemini_model_primary}@{settings.google_cloud_location}", "scan_prompt_injection"],
            thought_summary=a1_thoughts,
            security_alerts=a1_alerts,
        )
    )

    # Stage 3: Agent 2 — Medical Code & supportingInfo Mapper
    mapping, a2_thoughts, a2_usage, a2_ms = run_agent2_code_mapper(
        raw_claim_use=claim.get("claim_use", "preauthorization"),
        extraction=extraction,
        documents=documents,
        use_llm_disambiguation=True,
    )
    total_in += a2_usage["input_tokens"]
    total_out += a2_usage["output_tokens"]
    total_think += a2_usage["thinking_tokens"]
    total_usd += a2_usage["estimated_usd"]

    traces.append(
        StageTrace(
            stage_name="Agent 2: Code & supportingInfo Mapper",
            status="WARN" if mapping.unmapped_warnings else "PASS",
            latency_ms=a2_ms,
            inputs_summary=f"{len(extraction.diagnoses)} diagnoses, {len(extraction.bill_lines)} bill items, Claim.use={claim.get('claim_use')}",
            outputs_summary=(
                f"Mapped {len(mapping.diagnoses)} ICD-10 codes, {len(mapping.procedures)} package codes, "
                f"{len(mapping.supporting_info)} supportingInfo refs; Claim.use='{mapping.claim_use}'."
            ),
            tool_calls=["reference_codes_lookup", "normalize_claim_use"],
            thought_summary=a2_thoughts,
        )
    )

    payer_rulebook = get_payer_rulebook(claim.get("payer_id", "SYN-PAYER-STAR-01"))
    addenda = repo.list_addenda(claim_id)

    return _finalize_from_fhir_and_tpa(
        repo=repo,
        claim=claim,
        extraction=extraction,
        mapping=mapping,
        documents=documents,
        doc_bytes_map=doc_bytes_map,
        payer_rulebook=payer_rulebook,
        addenda=addenda,
        prior_traces=traces,
        prior_alerts=all_alerts,
        prior_tokens=(total_in, total_out, total_think, total_usd),
        actor_role=actor_role,
        actor_id=actor_id,
        trigger="initial",
        before_run=None,
    )


def _finalize_from_fhir_and_tpa(
    repo: RepositoryProtocol,
    claim: dict[str, Any],
    extraction: ExtractedClaimData,
    mapping: CodeMappingResult,
    documents: list[DocumentRecord],
    doc_bytes_map: dict[str, bytes],
    payer_rulebook: dict[str, Any],
    addenda: list[dict[str, Any]],
    prior_traces: list[StageTrace],
    prior_alerts: list[SecurityAlert],
    prior_tokens: tuple[int, int, int, Decimal],
    actor_role: str,
    actor_id: str,
    trigger: str,
    before_run: dict[str, Any] | None,
) -> dict[str, Any]:
    settings = get_settings()
    claim_id = claim["claim_id"]
    total_in, total_out, total_think, total_usd = prior_tokens
    traces = list(prior_traces)
    all_alerts = list(prior_alerts)

    # Stage 4: Deterministic NHCX FHIR R4 ClaimBundle Builder
    t_b = time.perf_counter()
    bundle = build_nhcx_claim_bundle(
        claim_id=claim_id,
        claim_meta=claim,
        extraction=extraction,
        mapping=mapping,
        documents=documents,
        doc_bytes_map=doc_bytes_map,
        addenda=addenda,
    )
    b_ms = int((time.perf_counter() - t_b) * 1000)
    traces.append(
        StageTrace(
            stage_name="Deterministic FHIR R4 Builder",
            status="PASS",
            latency_ms=b_ms,
            inputs_summary=f"HFR={claim.get('hospital_hfr_id')}, {len(documents)} docs, {len(addenda)} signed addenda",
            outputs_summary=f"Generated Bundle(type='collection') with {len(bundle.get('entry', []))} entries and +05:30 IST timestamps.",
            tool_calls=["build_nhcx_claim_bundle"],
        )
    )

    # Stage 5: Deterministic Layer-1 Validator & Decimal Arithmetic
    t_v = time.perf_counter()
    validator = validate_nhcx_bundle_layer1(
        bundle=bundle,
        expected_hfr_id=claim.get("hospital_hfr_id", settings.hospital_hfr_id),
        extraction=extraction,
        payer_rulebook=payer_rulebook,
    )
    v_ms = int((time.perf_counter() - t_v) * 1000)
    traces.append(
        StageTrace(
            stage_name="Deterministic Validator (Layer-1 + Decimal)",
            status="PASS" if validator.layer1_passed else "FAIL",
            latency_ms=v_ms,
            inputs_summary=f"Bundle {bundle.get('id')} ({len(bundle.get('entry', []))} entries)",
            outputs_summary=(
                f"Layer-1 {'PASS' if validator.layer1_passed else 'FAIL'} ({validator.error_count} errors, "
                f"Itemized=Rs. {validator.arithmetic.computed_itemized_sum_inr} vs Stated=Rs. {validator.arithmetic.stated_bill_grand_total_inr})."
            ),
            tool_calls=["validate_nhcx_bundle_layer1", "compute_decimal_arithmetic"],
        )
    )

    # Stage 6: Agent 3 Adversarial TPA Adjudicator + Deterministic Scorer
    a3_notes, a3_thoughts, a3_usage, a3_ms = run_agent3_tpa_adjudicator(
        claim_meta=claim,
        extraction=extraction,
        mapping=mapping,
        validator=validator,
        payer_rulebook=payer_rulebook,
        addenda=addenda,
    )
    total_in += a3_usage["input_tokens"]
    total_out += a3_usage["output_tokens"]
    total_think += a3_usage["thinking_tokens"]
    total_usd += a3_usage["estimated_usd"]

    if a3_notes.detected_manipulation_attempt and not all_alerts:
        sec = SecurityAlert(
            alert_id=f"SEC-{uuid.uuid4().hex[:8].upper()}",
            doc_id="extraction-context",
            pattern_matched="AGENT3_MANIPULATION_DETECTED",
            excerpt_redacted=redact_pii(a3_notes.manipulation_notes[:140]),
            action_taken="BLOCKED_UNTRUSTED_OVERRIDE",
            timestamp_ist=_now_ist(),
        )
        all_alerts.append(sec)
        repo.append_audit_log(
            claim_id=claim_id,
            event_type="SECURITY_ALERT",
            actor_role=actor_role,
            actor_id=actor_id,
            summary="Agent 3 detected untrusted policy-override attempt and refused manipulation.",
            security_alert=sec.excerpt_redacted,
        )

    tpa_result = evaluate_tpa_rules_deterministic(
        claim_meta=claim,
        extraction=extraction,
        mapping=mapping,
        validator=validator,
        documents=documents,
        payer_rulebook=payer_rulebook,
        addenda=addenda,
        agent3_notes=a3_notes,
    )

    traces.append(
        StageTrace(
            stage_name="Agent 3: TPA Adjudicator & Scorer",
            status="PASS" if tpa_result.blocking_query_count == 0 else "WARN",
            latency_ms=a3_ms,
            inputs_summary=f"7 policy rules ({payer_rulebook['payer_id']}) + Layer-1 validator report",
            outputs_summary=(
                f"Readiness={tpa_result.readiness_score}/100, BlockingQueries={tpa_result.blocking_query_count}, "
                f"Est.Deduction=Rs. {tpa_result.total_deduction_risk_inr}."
            ),
            tool_calls=[f"gemini:{settings.gemini_model_primary}@{settings.google_cloud_location}", "evaluate_tpa_rules_deterministic"],
            thought_summary=a3_thoughts,
            security_alerts=[a for a in all_alerts if a.pattern_matched == "AGENT3_MANIPULATION_DETECTED"],
        )
    )

    existing_runs = repo.list_audit_runs(claim_id)
    run_number = len(existing_runs) + 1
    run_id = f"run-{run_number:02d}-{uuid.uuid4().hex[:6]}"

    # Persist FHIR bundle & exports to GCS
    bundle_bytes = json.dumps(bundle, indent=2, ensure_ascii=False).encode("utf-8")
    bundle_gcs_uri = repo.upload_bytes(
        f"bundles/{claim_id}/{run_id}/claim_bundle.json",
        bundle_bytes,
        "application/fhir+json",
    )

    # Compute Before vs After diff if this is a re-audit
    diff_summary: dict[str, Any] | None = None
    if before_run is not None:
        b_tpa = before_run.get("tpa_verdicts") or {}
        b_fail_ids = {
            v["rule_id"] for v in b_tpa.get("verdicts", []) if v.get("verdict") != "PASS"
        }
        a_pass_ids = {
            v.rule_id for v in tpa_result.verdicts if v.verdict == "PASS"
        }
        resolved = sorted(b_fail_ids & a_pass_ids)
        b_score = int(b_tpa.get("readiness_score", 0))
        b_block = int(b_tpa.get("blocking_query_count", 0))
        b_ded = str(b_tpa.get("total_deduction_risk_inr", "0.00"))
        diff_obj = RunDiffSummary(
            before_run_id=before_run["run_id"],
            after_run_id=run_id,
            before_score=b_score,
            after_score=tpa_result.readiness_score,
            before_blocking_queries=b_block,
            after_blocking_queries=tpa_result.blocking_query_count,
            before_deduction_risk_inr=b_ded,
            after_deduction_risk_inr=tpa_result.total_deduction_risk_inr,
            resolved_rules=resolved,
            summary_text=(
                f"Readiness: {b_score} -> {tpa_result.readiness_score} | "
                f"Blocking Queries: {b_block} -> {tpa_result.blocking_query_count} | "
                f"Deduction Risk: Rs. {b_ded} -> Rs. {tpa_result.total_deduction_risk_inr}"
            ),
        )
        diff_summary = diff_obj.model_dump()

    total_latency_ms = sum(t.latency_ms for t in traces)
    telemetry = RunTelemetry(
        model_primary=settings.gemini_model_primary,
        model_fast=settings.gemini_model_fast,
        input_tokens=total_in,
        output_tokens=total_out,
        thinking_tokens=total_think,
        total_latency_ms=total_latency_ms,
        estimated_usd=f"{total_usd:.6f}",
        cached_replay=False,
    )

    run_record: dict[str, Any] = {
        "run_id": run_id,
        "run_number": run_number,
        "trigger": trigger,
        "extraction_json": redact_structure(extraction.model_dump()),
        "code_mapping_json": mapping.model_dump(),
        "fhir_bundle_gcs_uri": bundle_gcs_uri,
        "fhir_bundle_preview": _compact_bundle_for_firestore(bundle),
        "validator_report": validator.model_dump(),
        "tpa_verdicts": tpa_result.model_dump(),
        "readiness_score": tpa_result.readiness_score,
        "before_run_id": before_run["run_id"] if before_run else "",
        "diff_summary": diff_summary,
        "trace_stages": [t.model_dump() for t in traces],
        "security_alerts": [a.model_dump() for a in all_alerts],
        "telemetry": telemetry.model_dump(),
        "created_at": _now_ist(),
    }

    repo.save_audit_run(claim_id, run_id, run_record)
    repo.record_telemetry(total_in, total_out, total_think, total_usd, cached_replay=False)

    # Update Claim status & summary KPIs
    if tpa_result.blocking_query_count == 0 and validator.layer1_passed:
        new_status = "Clean Claim Ready"
    else:
        new_status = "Action Needed (Query Risk)"

    claim["status"] = new_status
    claim["claim_use"] = mapping.claim_use
    claim["readiness_score"] = tpa_result.readiness_score
    claim["blocking_query_count"] = tpa_result.blocking_query_count
    claim["deduction_risk_inr"] = tpa_result.total_deduction_risk_inr
    claim["security_alert_count"] = len(all_alerts)
    claim["latest_run_id"] = run_id
    claim["updated_at"] = _now_ist()
    repo.save_claim(claim_id, claim)

    # Pre-render export HTML & deduction JSON into GCS exports/ (30-day lifecycle)
    repo.upload_bytes(
        f"exports/{claim_id}/{run_id}/audit-report.html",
        render_audit_report_html(claim, run_record).encode("utf-8"),
        "text/html",
    )
    repo.upload_bytes(
        f"exports/{claim_id}/{run_id}/audit-report.md",
        render_audit_report_markdown(claim, run_record).encode("utf-8"),
        "text/markdown",
    )
    repo.upload_bytes(
        f"exports/{claim_id}/{run_id}/deduction-summary.json",
        json.dumps(build_deduction_summary_json(claim, run_record), indent=2).encode("utf-8"),
        "application/json",
    )

    repo.append_audit_log(
        claim_id=claim_id,
        event_type="AUDIT_COMPLETED" if trigger == "initial" else "ADDENDUM_REAUDIT_COMPLETED",
        actor_role=actor_role,
        actor_id=actor_id,
        summary=(
            f"Run {run_id} ({trigger}): Readiness={tpa_result.readiness_score}/100, "
            f"Blocking={tpa_result.blocking_query_count}, Cost=${total_usd:.6f}."
        ),
    )
    return run_record


def _compact_bundle_for_firestore(bundle: dict[str, Any]) -> dict[str, Any]:
    """Keep full Bundle structure in Firestore preview while replacing bulky base64 strings with byte-size markers."""
    copy_b = json.loads(json.dumps(bundle))
    for entry in copy_b.get("entry") or []:
        res = entry.get("resource") or {}
        if res.get("resourceType") == "DocumentReference":
            for c in res.get("content") or []:
                att = c.get("attachment") or {}
                b64 = att.get("data", "")
                if b64:
                    att["data"] = f"<SINGLE_PASS_BASE64 len={len(b64)} chars; full payload in GCS>"
    return copy_b


def run_addendum_reaudit(
    repo: RepositoryProtocol,
    claim_id: str,
    submission: AddendumSubmission,
    actor_role: str,
    actor_id: str,
) -> dict[str, Any]:
    """Duty Doctor 1-tap addendum sign-off -> appends +05:30 DocumentReference -> re-runs Builder+Validator+TPA (F10)."""
    claim = repo.get_claim(claim_id)
    if not claim:
        raise ValueError(f"Claim '{claim_id}' not found.")
    runs = repo.list_audit_runs(claim_id)
    if not runs:
        raise ValueError("Run an initial audit before signing an addendum.")
    before_run = runs[-1]

    addendum_id = f"add-{len(repo.list_addenda(claim_id)) + 1:02d}-{uuid.uuid4().hex[:6]}"
    signed_at = _now_ist()
    addendum_record = {
        "addendum_id": addendum_id,
        "claim_id": claim_id,
        "practitioner_name": submission.practitioner_name,
        "practitioner_id": submission.practitioner_id,
        "items": [item.model_dump() for item in submission.items],
        "signed_at": signed_at,
    }
    repo.save_addendum(claim_id, addendum_id, addendum_record)
    claim["status"] = "Addendum Signed"
    claim["updated_at"] = signed_at
    repo.save_claim(claim_id, claim)

    repo.append_audit_log(
        claim_id=claim_id,
        event_type="DOCTOR_ADDENDUM_SIGNED",
        actor_role=actor_role,
        actor_id=submission.practitioner_id,
        summary=f"Duty Doctor signed addendum {addendum_id} covering {len(submission.items)} item(s).",
    )

    extraction = ExtractedClaimData.model_validate(before_run["extraction_json"])
    mapping = CodeMappingResult.model_validate(before_run["code_mapping_json"])
    documents = [DocumentRecord(**d) for d in repo.list_documents(claim_id)]
    doc_bytes_map = {doc.doc_id: repo.download_bytes(doc.gcs_uri) for doc in documents}
    payer_rulebook = get_payer_rulebook(claim.get("payer_id", "SYN-PAYER-STAR-01"))
    addenda = repo.list_addenda(claim_id)
    prior_alerts = [SecurityAlert.model_validate(a) for a in before_run.get("security_alerts", [])]

    reuse_trace = StageTrace(
        stage_name="Addendum Resume (Skipped Agent 1 & 2)",
        status="PASS",
        latency_ms=0,
        inputs_summary=f"Reused verified extraction & codes from {before_run['run_id']}",
        outputs_summary=f"Appended +05:30 DocumentReference {addendum_id} signed by {submission.practitioner_name}.",
        tool_calls=["append_addendum_document_reference"],
    )

    return _finalize_from_fhir_and_tpa(
        repo=repo,
        claim=claim,
        extraction=extraction,
        mapping=mapping,
        documents=documents,
        doc_bytes_map=doc_bytes_map,
        payer_rulebook=payer_rulebook,
        addenda=addenda,
        prior_traces=[reuse_trace],
        prior_alerts=prior_alerts,
        prior_tokens=(0, 0, 0, Decimal("0.000000")),
        actor_role=actor_role,
        actor_id=submission.practitioner_id,
        trigger="addendum_reaudit",
        before_run=before_run,
    )
