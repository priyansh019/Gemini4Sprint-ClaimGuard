"""ClaimGuard NHCX — FastAPI Web Application & API Orchestrator."""

from __future__ import annotations

import json
import logging
import sys
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import RoleType, TEMPLATES_DIR, get_settings
from app.models import AddendumItemInput, AddendumSubmission, ClaimCreateRequest, ExportConfirmRequest
from app.services.demo_loader import DEMO_CASE_SPECS_META, load_demo_case
from app.services.exports import (
    build_deduction_summary_json,
    render_audit_report_html,
    render_audit_report_markdown,
)
from app.services.pipeline import run_addendum_reaudit, run_full_audit_pipeline
from app.services.precheck import run_precheck
from app.services.rules_engine import get_payer_rulebook, load_payer_rulebooks
from app.services.security import get_auth_provider, get_rate_limiter, redact_pii
from app.services.sla import compute_sla_status
from app.services.storage import get_repository

IST = timezone(timedelta(hours=5, minutes=30))


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "severity": record.levelname,
            "logger": record.name,
            "message": redact_pii(record.getMessage()),
            "timestamp": datetime.now(IST).isoformat(timespec="seconds"),
        }
        return json.dumps(payload, ensure_ascii=False)


handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(JsonLogFormatter())
logging.basicConfig(level=logging.INFO, handlers=[handler])
logger = logging.getLogger("claimguard.api")

app = FastAPI(
    title="ClaimGuard NHCX",
    description="Inspectable multimodal pre-submission cashless claim auditor for ABDM NHCX (Sandbox Only)",
    version="1.0.0",
)
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _now_ist() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def _base_context(request: Request) -> dict[str, Any]:
    settings = get_settings()
    repo = get_repository()
    user = get_auth_provider().get_current_user(request)
    telemetry = repo.get_telemetry_summary()
    cached_replay = bool(repo.get_app_flag("cached_demo_replay", settings.cached_demo_replay_default))
    return {
        "user": user,
        "settings": settings,
        "telemetry": telemetry,
        "cached_replay": cached_replay,
        "payer_rulebooks": load_payer_rulebooks(),
        "demo_cases": DEMO_CASE_SPECS_META,
    }


@app.get("/healthz")
@app.get("/health")
@app.get("/livez")
def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "claimguard-nhcx", "timestamp_ist": _now_ist()}


@app.get("/readyz")
def readyz() -> JSONResponse:
    settings = get_settings()
    repo = get_repository()
    try:
        storage_status = repo.health_check()
        ok = storage_status["firestore"].startswith("ok") and storage_status["gcs"].startswith("ok")
        status_code = 200 if ok else 503
        return JSONResponse(
            status_code=status_code,
            content={
                "status": "ready" if ok else "degraded",
                "checks": {
                    **storage_status,
                    "gemini_primary": f"{settings.gemini_model_primary}@{settings.google_cloud_location}",
                    "gemini_fast": f"{settings.gemini_model_fast}@{settings.google_cloud_fast_location}",
                    "layer1_fhir_validator": "active",
                    "layer2_healthcare_api": "enabled" if settings.enable_healthcare_api_layer2 else "disabled",
                },
            },
        )
    except Exception as exc:
        logger.error(f"Readiness check failed: {exc}")
        return JSONResponse(status_code=503, content={"status": "error", "detail": str(exc)})


@app.post("/auth/switch-role")
async def switch_role(
    request: Request,
    role: RoleType = Form(...),
    next_url: str = Form("/"),
) -> Response:
    resp = RedirectResponse(url=next_url or "/", status_code=303)
    get_auth_provider().set_role(resp, role)
    return resp


@app.get("/", response_class=HTMLResponse)
def dashboard_page(
    request: Request,
    q: str = Query("", description="Filter by Claim ID, number, or patient alias"),
    status: str = Query("", description="Filter by lifecycle status"),
    risk: str = Query("", description="Filter by risk level: high|medium|low"),
    payer_id: str = Query("", description="Filter by payer_id"),
) -> HTMLResponse:
    repo = get_repository()
    claims = repo.list_claims()

    enriched: list[dict[str, Any]] = []
    for c in claims:
        score = int(c.get("readiness_score", 0))
        blocking = int(c.get("blocking_query_count", 0))
        risk_tier = "high" if (blocking > 0 or (c.get("latest_run_id") and score < 70)) else ("medium" if score < 90 and c.get("latest_run_id") else "low")
        c_copy = dict(c)
        c_copy["risk_tier"] = risk_tier
        c_copy["sla"] = compute_sla_status(c)
        enriched.append(c_copy)

    filtered = []
    q_low = q.strip().lower()
    for c in enriched:
        if q_low and q_low not in f"{c.get('claim_id')} {c.get('claim_number')} {c.get('patient_alias')}".lower():
            continue
        if status and c.get("status") != status:
            continue
        if risk and c.get("risk_tier") != risk:
            continue
        if payer_id and c.get("payer_id") != payer_id:
            continue
        filtered.append(c)

    ctx = _base_context(request)
    ctx.update(
        {
            "claims": filtered,
            "total_claims": len(enriched),
            "action_needed_count": sum(1 for c in enriched if c.get("blocking_query_count", 0) > 0),
            "ready_count": sum(1 for c in enriched if c.get("status") in {"Clean Claim Ready", "Exported (Sandbox)"}),
            "filters": {"q": q, "status": status, "risk": risk, "payer_id": payer_id},
            "audit_logs": repo.list_audit_logs(limit=25),
        }
    )
    return templates.TemplateResponse(request=request, name="dashboard.html", context=ctx)


@app.get("/claims/new", response_class=HTMLResponse)
def new_claim_page(request: Request) -> HTMLResponse:
    ctx = _base_context(request)
    return templates.TemplateResponse(request=request, name="new_claim.html", context=ctx)


@app.get("/claims/{claim_id}", response_class=HTMLResponse)
def claim_detail_page(request: Request, claim_id: str) -> HTMLResponse:
    repo = get_repository()
    claim = repo.get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found")

    documents = repo.list_documents(claim_id)
    runs = repo.list_audit_runs(claim_id)
    latest_run = runs[-1] if runs else None
    previous_run = runs[-2] if len(runs) >= 2 else None
    addenda = repo.list_addenda(claim_id)
    logs = repo.list_audit_logs(limit=30, claim_id=claim_id)
    sla = compute_sla_status(claim)

    ctx = _base_context(request)
    ctx.update(
        {
            "claim": claim,
            "documents": documents,
            "runs": runs,
            "latest_run": latest_run,
            "previous_run": previous_run,
            "addenda": addenda,
            "claim_logs": logs,
            "sla": sla,
            "extraction_pretty": json.dumps(latest_run["extraction_json"], indent=2) if latest_run else "{}",
            "bundle_pretty": json.dumps(latest_run["fhir_bundle_preview"], indent=2) if latest_run else "{}",
            "before_pretty": json.dumps(previous_run["tpa_verdicts"], indent=2) if previous_run else "",
            "after_pretty": json.dumps(latest_run["tpa_verdicts"], indent=2) if latest_run else "",
        }
    )
    return templates.TemplateResponse(request=request, name="claim_detail.html", context=ctx)


# --- JSON API Endpoints ---
@app.get("/api/claims")
def api_list_claims(
    q: str = "",
    status: str = "",
    payer_id: str = "",
) -> dict[str, Any]:
    repo = get_repository()
    items = repo.list_claims()
    if q:
        ql = q.lower()
        items = [c for c in items if ql in f"{c.get('claim_id')} {c.get('claim_number')} {c.get('patient_alias')}".lower()]
    if status:
        items = [c for c in items if c.get("status") == status]
    if payer_id:
        items = [c for c in items if c.get("payer_id") == payer_id]
    return {"claims": items, "count": len(items)}


@app.post("/api/claims", status_code=201)
def api_create_claim(request: Request, payload: ClaimCreateRequest) -> dict[str, Any]:
    repo = get_repository()
    settings = get_settings()
    user = get_auth_provider().get_current_user(request)
    claim_id = f"CG-{datetime.now(IST).strftime('%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
    payer = get_payer_rulebook(payload.payer_id)
    now_ist = _now_ist()
    sla_min = payload.sla_window_minutes or (180 if payload.claim_use == "claim" else 60)

    record = {
        "claim_id": claim_id,
        "claim_number": f"NHCX-2026-{uuid.uuid4().hex[:5].upper()}",
        "patient_alias": redact_pii(payload.patient_alias),
        "status": "Draft",
        "payer_id": payer["payer_id"],
        "payer_name": payer["payer_name"],
        "claim_use": payload.claim_use,
        "admission_type": payload.admission_type,
        "hospital_hfr_id": settings.hospital_hfr_id,
        "hospital_intake_at": now_ist,
        "insurer_received_at": payload.insurer_received_at,
        "sla_window_minutes": sla_min,
        "readiness_score": 0,
        "blocking_query_count": 0,
        "deduction_risk_inr": "0.00",
        "security_alert_count": 0,
        "latest_run_id": "",
        "demo_case_key": "",
        "created_at": now_ist,
        "updated_at": now_ist,
    }
    repo.save_claim(claim_id, record)
    repo.append_audit_log(
        claim_id=claim_id,
        event_type="CLAIM_CREATED",
        actor_role=user["role"],
        actor_id=user["actor_id"],
        summary=f"Created claim {claim_id} ({record['claim_number']}) for payer {payer['payer_id']}.",
    )
    return record


@app.get("/api/claims/{claim_id}")
def api_get_claim(claim_id: str) -> dict[str, Any]:
    repo = get_repository()
    claim = repo.get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    runs = repo.list_audit_runs(claim_id)
    return {
        "claim": claim,
        "documents": repo.list_documents(claim_id),
        "latest_run": runs[-1] if runs else None,
        "addenda": repo.list_addenda(claim_id),
        "sla": compute_sla_status(claim),
    }


@app.post("/api/demo/load/{case_key}")
def api_load_demo_case(request: Request, case_key: str) -> dict[str, Any]:
    repo = get_repository()
    user = get_auth_provider().get_current_user(request)
    try:
        claim = load_demo_case(
            repo=repo,
            case_key=case_key,
            actor_role=user["role"],
            actor_id=user["actor_id"],
        )
        return {"status": "loaded", "claim": claim}
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/claims/{claim_id}/documents")
async def api_upload_document(
    request: Request,
    claim_id: str,
    slot: str = Form("admission_note"),
    file: UploadFile = File(...),
) -> JSONResponse:
    repo = get_repository()
    claim = repo.get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")

    user = get_auth_provider().get_current_user(request)
    raw_bytes = await file.read()
    existing_docs = repo.list_documents(claim_id)
    existing_hashes = [d["sha256"] for d in existing_docs]
    existing_total = sum(int(d.get("size_bytes", 0)) for d in existing_docs)

    pre = run_precheck(
        filename=file.filename or "upload.bin",
        declared_mime=file.content_type or "",
        raw_bytes=raw_bytes,
        existing_sha256s=existing_hashes,
        existing_claim_total_bytes=existing_total,
    )
    if not pre.passed:
        repo.append_audit_log(
            claim_id=claim_id,
            event_type="PRECHECK_REJECTED",
            actor_role=user["role"],
            actor_id=user["actor_id"],
            summary=f"Rejected upload {pre.filename}: {'; '.join(pre.errors)}",
            doc_sha256=pre.sha256,
        )
        return JSONResponse(status_code=422, content={"status": "rejected", "precheck": pre.model_dump()})

    doc_id = f"doc-{len(existing_docs) + 1:02d}-{pre.sha256[:8]}"
    safe_name = (file.filename or f"{doc_id}.bin").replace(" ", "_")
    gcs_uri = repo.upload_bytes(f"uploads/{claim_id}/{doc_id}/{safe_name}", raw_bytes, pre.mime_type)
    doc_record = {
        "doc_id": doc_id,
        "claim_id": claim_id,
        "slot": slot,
        "filename": safe_name,
        "mime_type": pre.mime_type,
        "size_bytes": pre.size_bytes,
        "sha256": pre.sha256,
        "gcs_uri": gcs_uri,
        "precheck_passed": True,
        "single_base64_verified": pre.single_base64_verified,
        "uploaded_by_role": user["role"],
        "uploaded_at": _now_ist(),
    }
    repo.save_document(claim_id, doc_id, doc_record)
    repo.append_audit_log(
        claim_id=claim_id,
        event_type="DOCUMENT_UPLOADED",
        actor_role=user["role"],
        actor_id=user["actor_id"],
        summary=f"Uploaded {safe_name} ({pre.size_bytes} B, slot={slot}, single-pass base64 verified).",
        doc_sha256=pre.sha256,
    )
    return JSONResponse(status_code=201, content={"status": "accepted", "document": doc_record, "precheck": pre.model_dump()})


@app.get("/api/claims/{claim_id}/documents/{doc_id}/preview")
def api_preview_document(claim_id: str, doc_id: str) -> Response:
    repo = get_repository()
    docs = repo.list_documents(claim_id)
    target = next((d for d in docs if d["doc_id"] == doc_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Document not found")
    data = repo.download_bytes(target["gcs_uri"])
    return Response(content=data, media_type=target["mime_type"])


@app.post("/api/claims/{claim_id}/audit")
def api_run_audit(request: Request, claim_id: str, force_live: bool = False) -> dict[str, Any]:
    repo = get_repository()
    user = get_auth_provider().get_current_user(request)
    allowed, remaining = get_rate_limiter().check_and_record(user["session_id"])
    if not allowed:
        raise HTTPException(status_code=429, detail="Session rate limit exceeded (max 40 audits/hour).")
    try:
        run_record = run_full_audit_pipeline(
            repo=repo,
            claim_id=claim_id,
            actor_role=user["role"],
            actor_id=user["actor_id"],
            force_live=force_live,
        )
        return {"status": "completed", "rate_remaining": remaining, "run": run_record}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error(f"Audit pipeline error on {claim_id}: {exc}")
        raise HTTPException(status_code=500, detail=f"Audit pipeline error: {exc}") from exc


@app.post("/api/claims/{claim_id}/addendum")
def api_submit_addendum(request: Request, claim_id: str, payload: AddendumSubmission) -> dict[str, Any]:
    repo = get_repository()
    user = get_auth_provider().get_current_user(request)
    try:
        run_record = run_addendum_reaudit(
            repo=repo,
            claim_id=claim_id,
            submission=payload,
            actor_role=user["role"],
            actor_id=user["actor_id"],
        )
        return {"status": "reaudited", "run": run_record}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/claims/{claim_id}/export-confirm")
def api_confirm_export(request: Request, claim_id: str, payload: ExportConfirmRequest) -> dict[str, Any]:
    repo = get_repository()
    claim = repo.get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    if not payload.acknowledgement:
        raise HTTPException(status_code=400, detail="Explicit human confirmation is required.")
    runs = repo.list_audit_runs(claim_id)
    if not runs:
        raise HTTPException(status_code=400, detail="Run an audit before exporting.")
    latest = runs[-1]
    if not latest.get("validator_report", {}).get("layer1_passed", False):
        raise HTTPException(status_code=400, detail="Cannot export: Layer-1 FHIR R4 validator reported errors.")

    user = get_auth_provider().get_current_user(request)
    claim["status"] = "Exported (Sandbox)"
    claim["exported_by"] = redact_pii(payload.confirmed_by_name)
    claim["exported_at"] = _now_ist()
    claim["updated_at"] = _now_ist()
    repo.save_claim(claim_id, claim)
    repo.append_audit_log(
        claim_id=claim_id,
        event_type="EXPORT_CONFIRMED_SANDBOX",
        actor_role=user["role"],
        actor_id=user["actor_id"],
        summary=f"Confirmed sandbox NHCX export by {payload.confirmed_by_name} (Score={claim.get('readiness_score')}/100).",
    )
    return {"status": "exported_sandbox", "claim": claim}


@app.get("/api/claims/{claim_id}/export/{artifact}")
def api_download_export(claim_id: str, artifact: str) -> Response:
    repo = get_repository()
    claim = repo.get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail="Claim not found")
    runs = repo.list_audit_runs(claim_id)
    if not runs:
        raise HTTPException(status_code=400, detail="No audit runs available to export.")
    latest = runs[-1]

    if artifact == "bundle.json":
        data = repo.download_bytes(latest["fhir_bundle_gcs_uri"])
        return Response(
            content=data,
            media_type="application/fhir+json",
            headers={"Content-Disposition": f'attachment; filename="{claim_id}_nhcx_claim_bundle.json"'},
        )
    if artifact == "audit-report.html":
        html_str = render_audit_report_html(claim, latest)
        return Response(
            content=html_str.encode("utf-8"),
            media_type="text/html",
            headers={"Content-Disposition": f'attachment; filename="{claim_id}_audit_report.html"'},
        )
    if artifact == "audit-report.md":
        md_str = render_audit_report_markdown(claim, latest)
        return Response(
            content=md_str.encode("utf-8"),
            media_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="{claim_id}_audit_report.md"'},
        )
    if artifact == "deduction-summary.json":
        summary = build_deduction_summary_json(claim, latest)
        return Response(
            content=json.dumps(summary, indent=2).encode("utf-8"),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{claim_id}_deduction_summary.json"'},
        )
    raise HTTPException(status_code=404, detail="Unknown export artifact")


@app.get("/api/admin/telemetry")
def api_admin_telemetry() -> dict[str, Any]:
    repo = get_repository()
    settings = get_settings()
    return {
        "telemetry": repo.get_telemetry_summary(),
        "cached_demo_replay": bool(repo.get_app_flag("cached_demo_replay", settings.cached_demo_replay_default)),
    }


@app.get("/api/admin/audit-logs")
def api_admin_audit_logs(limit: int = 50, claim_id: str | None = None) -> dict[str, Any]:
    repo = get_repository()
    logs = repo.list_audit_logs(limit=limit, claim_id=claim_id)
    return {"logs": logs, "count": len(logs)}


@app.post("/api/admin/replay-mode")
def api_toggle_replay_mode(request: Request, enabled: bool = Form(...)) -> dict[str, Any]:
    repo = get_repository()
    user = get_auth_provider().get_current_user(request)
    repo.set_app_flag("cached_demo_replay", enabled)
    repo.append_audit_log(
        claim_id="GLOBAL",
        event_type="REPLAY_MODE_TOGGLED",
        actor_role=user["role"],
        actor_id=user["actor_id"],
        summary=f"Set Cached Demo Replay mode to {enabled}.",
    )
    return {"cached_demo_replay": enabled}
