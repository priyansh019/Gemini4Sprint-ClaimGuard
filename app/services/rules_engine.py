"""Deterministic TPA Policy Rule Evaluator & Weighted Readiness Scorer (F8, F10)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from app.config import DATA_DIR
from app.models import (
    Agent3AdjudicationNotes,
    CodeMappingResult,
    DocumentRecord,
    ExtractedClaimData,
    RuleVerdict,
    TPAAuditResult,
    ValidatorReport,
)
from app.services.fhir_builder import load_reference_codes, parse_decimal, to_ist_iso

IST = timezone(timedelta(hours=5, minutes=30))


def load_payer_rulebooks() -> list[dict[str, Any]]:
    return json.loads((DATA_DIR / "payer_rulebooks.json").read_text(encoding="utf-8"))


def get_payer_rulebook(payer_id: str) -> dict[str, Any]:
    books = load_payer_rulebooks()
    for b in books:
        if b["payer_id"] == payer_id:
            return b
    return books[0]


def _is_missing_or_unreadable(val: str | None) -> bool:
    if not val:
        return True
    return val.strip().lower() in {"", "missing", "unreadable", "unknown", "none", "n/a"}


def _parse_dt_ist(raw_ts: str | None) -> tuple[datetime | None, bool]:
    if _is_missing_or_unreadable(raw_ts):
        return None, False
    text = (raw_ts or "").strip()
    had_z = text.endswith("Z") or text.endswith("z")
    norm = text[:-1] + "+00:00" if had_z else text
    try:
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST), had_z
    except ValueError:
        iso, z_flag = to_ist_iso(text)
        try:
            return datetime.fromisoformat(iso), z_flag or had_z
        except ValueError:
            return None, had_z


def evaluate_tpa_rules_deterministic(
    claim_meta: dict[str, Any],
    extraction: ExtractedClaimData,
    mapping: CodeMappingResult,
    validator: ValidatorReport,
    documents: list[DocumentRecord],
    payer_rulebook: dict[str, Any],
    addenda: list[dict[str, Any]] | None = None,
    agent3_notes: Agent3AdjudicationNotes | None = None,
) -> TPAAuditResult:
    """Evaluate SYN-ICU-01..SYN-DATE-01 deterministically and compute Readiness Score (0-100)."""
    ref_codes = load_reference_codes()
    restricted_abx_kws = [k.lower() for k in ref_codes.get("restricted_antibiotics", [])]
    rules_meta = {r["rule_id"]: r for r in payer_rulebook.get("rules", [])}
    comments_by_rule = (
        {c.rule_id: c for c in agent3_notes.rule_comments} if agent3_notes else {}
    )

    # Collect signed Duty Doctor confirmations by rule_id (only confirmed ones satisfy proof)
    confirmed_addenda: dict[str, dict[str, Any]] = {}
    for add in addenda or []:
        for item in add.get("items", []):
            if item.get("decision") == "confirm":
                confirmed_addenda[item["rule_id"]] = item

    verdicts: list[RuleVerdict] = []
    penalty_points = 0
    total_deduction = Decimal("0.00")

    def _comment_suffix(rule_id: str) -> str:
        c = comments_by_rule.get(rule_id)
        if c and c.policy_risk_rationale:
            return f" [TPA AI Rationale: {c.policy_risk_rationale}]"
        return ""

    # --- 1. SYN-ICU-01: ICU Admission Severity & Monitoring Proof ---
    r_icu = rules_meta["SYN-ICU-01"]
    icu_billed = extraction.icu_days > 0 or any(
        l.category == "room_icu" or "icu" in l.description.lower()
        for l in extraction.bill_lines
    )
    icu_billed_amt = sum(
        (
            parse_decimal(l.line_total_inr, "0.00")
            for l in extraction.bill_lines
            if l.category == "room_icu" or "icu" in l.description.lower()
        ),
        Decimal("0.00"),
    )
    spo2_val = extraction.vitals.spo2_percent.value if extraction.vitals.spo2_percent else ""
    sofa_val = extraction.vitals.sofa_score.value if extraction.vitals.sofa_score else ""
    gcs_val = extraction.vitals.gcs_score.value if extraction.vitals.gcs_score else ""
    organ_val = extraction.vitals.oxygen_or_organ_support.value if extraction.vitals.oxygen_or_organ_support else ""

    icu_add = confirmed_addenda.get("SYN-ICU-01")
    has_spo2 = not _is_missing_or_unreadable(spo2_val) or (
        icu_add is not None and not _is_missing_or_unreadable(icu_add.get("spo2_value"))
    )
    has_severity = (
        not _is_missing_or_unreadable(sofa_val)
        or not _is_missing_or_unreadable(gcs_val)
        or not _is_missing_or_unreadable(organ_val)
        or (icu_add is not None and not _is_missing_or_unreadable(icu_add.get("sofa_or_gcs_value")))
    )

    if not icu_billed:
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ICU-01",
                title=r_icu["title"],
                clause_citation=r_icu["clause_citation"],
                verdict="PASS",
                severity="ADVISORY",
                estimated_deduction_inr="0.00",
                finding="No ICU bed charges billed; critical care necessity check not triggered.",
            )
        )
    elif has_spo2 and has_severity:
        add_note = (
            f" Verified by Duty Doctor addendum (SpO2={icu_add.get('spo2_value')}, Severity={icu_add.get('sofa_or_gcs_value')})."
            if icu_add
            else f" Documented SpO2={spo2_val}, SOFA/GCS={sofa_val or gcs_val or organ_val}."
        )
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ICU-01",
                title=r_icu["title"],
                clause_citation=r_icu["clause_citation"],
                verdict="PASS",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding=f"ICU admission medical necessity substantiated.{add_note}",
            )
        )
    else:
        missing_parts = []
        if not has_spo2:
            missing_parts.append("SpO2 / oxygen saturation reading")
        if not has_severity:
            missing_parts.append("SOFA / GCS severity score or organ-support proof")
        penalty_points += int(r_icu["weight"])
        total_deduction += icu_billed_amt
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ICU-01",
                title=r_icu["title"],
                clause_citation=r_icu["clause_citation"],
                verdict="FAIL",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr=f"{icu_billed_amt:.2f}",
                finding=f"ICU charges (Rs. {icu_billed_amt:.2f}) lack required critical-care severity evidence.{_comment_suffix('SYN-ICU-01')}",
                missing_proof=", ".join(missing_parts),
                remediation_prompt="Confirm true measured SpO2 %, SOFA/GCS score, and respiratory/vasopressor support from bedside chart.",
                clinician_checklist_field="spo2_and_sofa",
            )
        )

    # --- 2. SYN-ABX-01: Restricted High-End Antibiotic Justification ---
    r_abx = rules_meta["SYN-ABX-01"]
    restricted_meds = [
        m
        for m in extraction.medications
        if m.is_high_cost_or_restricted
        or any(kw in m.name.lower() for kw in restricted_abx_kws)
    ]
    restricted_bill_amt = sum(
        (
            parse_decimal(l.line_total_inr, "0.00")
            for l in extraction.bill_lines
            if any(kw in l.description.lower() for kw in restricted_abx_kws)
        ),
        Decimal("0.00"),
    )
    if not restricted_meds and restricted_bill_amt > Decimal("0.00"):
        from app.models import MedicationItem

        restricted_meds = [MedicationItem(name="Restricted IV Antimicrobial (Billed)", is_high_cost_or_restricted=True)]

    abx_add = confirmed_addenda.get("SYN-ABX-01")
    has_culture_report = any(
        "culture" in lab.test_name.lower() and lab.is_attached_report
        for lab in extraction.lab_results
    )
    has_abx_justification = (
        has_culture_report
        or (restricted_meds and all(m.justification_present for m in restricted_meds))
        or (abx_add is not None and not _is_missing_or_unreadable(abx_add.get("culture_or_empiric_rationale")))
    )

    if not restricted_meds:
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ABX-01",
                title=r_abx["title"],
                clause_citation=r_abx["clause_citation"],
                verdict="PASS",
                severity="ADVISORY",
                estimated_deduction_inr="0.00",
                finding="No restricted carbapenem/polymyxin/glycopeptide antibiotics prescribed or billed.",
            )
        )
    elif has_abx_justification:
        note = (
            f" Duty Doctor signed rationale: {abx_add.get('culture_or_empiric_rationale')}"
            if abx_add
            else " Supporting culture/sensitivity or empiric sepsis rationale documented."
        )
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ABX-01",
                title=r_abx["title"],
                clause_citation=r_abx["clause_citation"],
                verdict="PASS",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding=f"Restricted antibiotic usage justified.{note}",
            )
        )
    else:
        med_names = ", ".join(m.name for m in restricted_meds)
        penalty_points += int(r_abx["weight"])
        total_deduction += restricted_bill_amt
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ABX-01",
                title=r_abx["title"],
                clause_citation=r_abx["clause_citation"],
                verdict="FAIL",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr=f"{restricted_bill_amt:.2f}",
                finding=f"Restricted antibiotic ({med_names}, Rs. {restricted_bill_amt:.2f}) lacks attached culture/sensitivity report or documented empiric sepsis rationale.{_comment_suffix('SYN-ABX-01')}",
                missing_proof="Blood/fluid culture & sensitivity report or signed empiric sepsis protocol note",
                remediation_prompt="Attach culture report or record true empiric sepsis justification (e.g., pending culture on septic shock).",
                clinician_checklist_field="antibiotic_rationale",
            )
        )

    # --- 3. SYN-DOC-01: Mandatory Diagnostic & Clinical Attachment Completeness ---
    r_doc = rules_meta["SYN-DOC-01"]
    doc_add = confirmed_addenda.get("SYN-DOC-01")
    attached_slots = {d.slot for d in documents}
    missing_refs = list(extraction.referenced_missing_reports)
    unreadable_list = list(extraction.unreadable_fields)
    if "lab_report" not in attached_slots and any(l.category == "diagnostics" for l in extraction.bill_lines):
        if "Diagnostic lab report PDF/scan" not in missing_refs:
            missing_refs.append("Diagnostic lab report PDF/scan")

    if (not missing_refs and not unreadable_list) or doc_add is not None:
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-DOC-01",
                title=r_doc["title"],
                clause_citation=r_doc["clause_citation"],
                verdict="PASS",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding="All billed/referenced diagnostic reports and clinical sheets are attached and legible."
                if not doc_add
                else f"Missing/illegible clinical records clarified via Duty Doctor addendum: {doc_add.get('clinician_note')}",
            )
        )
    else:
        penalty_points += int(r_doc["weight"])
        gaps = []
        if missing_refs:
            gaps.append(f"Missing reports: {', '.join(missing_refs)}")
        if unreadable_list:
            gaps.append(f"Illegible fields requiring human verification: {', '.join(unreadable_list)}")
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-DOC-01",
                title=r_doc["title"],
                clause_citation=r_doc["clause_citation"],
                verdict="FAIL",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding=f"Supporting documentation incomplete: {'; '.join(gaps)}.{_comment_suffix('SYN-DOC-01')}",
                missing_proof="; ".join(gaps),
                remediation_prompt="Upload missing lab/culture PDF or clarify unreadable handwritten fields.",
                clinician_checklist_field="clinician_note",
            )
        )

    # --- 4. SYN-ROOM-01: Room-Rent Sub-Limit & Proportionate Deduction Alert ---
    r_room = rules_meta["SYN-ROOM-01"]
    room_rate = parse_decimal(validator.arithmetic.room_rent_per_day_inr, "0.00")
    room_cap = parse_decimal(validator.arithmetic.room_rent_cap_inr, "5000.00")
    excess_ratio = parse_decimal(validator.arithmetic.room_rent_excess_ratio, "0.00")

    if room_rate > room_cap and room_cap > Decimal("0.00"):
        associated = sum(
            (
                parse_decimal(l.line_total_inr, "0.00")
                for l in extraction.bill_lines
                if l.category in {"procedure_ot", "consultation", "room_ward"}
            ),
            Decimal("0.00"),
        )
        prop_ded = (associated * excess_ratio).quantize(Decimal("0.01"))
        penalty_points += int(r_room["weight"])
        total_deduction += prop_ded
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ROOM-01",
                title=r_room["title"],
                clause_citation=r_room["clause_citation"],
                verdict="WARN",
                severity="DEDUCTION_RISK",
                estimated_deduction_inr=f"{prop_ded:.2f}",
                finding=f"Billed room rent Rs. {room_rate:.2f}/day exceeds policy cap Rs. {room_cap:.2f}/day; triggers proportionate deduction risk of Rs. {prop_ded:.2f}.{_comment_suffix('SYN-ROOM-01')}",
                missing_proof="Patient room-upgrade consent & differential billing waiver or category downgrade",
                remediation_prompt="Inform patient/family of room-rent proportionate deduction or attach eligible ward tariff.",
            )
        )
    else:
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-ROOM-01",
                title=r_room["title"],
                clause_citation=r_room["clause_citation"],
                verdict="PASS",
                severity="DEDUCTION_RISK",
                estimated_deduction_inr="0.00",
                finding=f"Room rent (Rs. {room_rate:.2f}/day) is within policy sub-limit (Rs. {room_cap:.2f}/day).",
            )
        )

    # --- 5. SYN-TIME-01: Cashless Everywhere Pre-Auth Filing Window ---
    r_time = rules_meta["SYN-TIME-01"]
    adm_dt, _ = _parse_dt_ist(extraction.admission_timestamp_raw.value)
    pre_dt, _ = _parse_dt_ist(extraction.preauth_filed_timestamp_raw.value)
    adm_type = claim_meta.get("admission_type", "emergency")
    time_add = confirmed_addenda.get("SYN-TIME-01")
    timing_ok = True
    timing_msg = "Cashless pre-authorization filing window satisfied."

    if adm_dt and pre_dt:
        diff_hours = (adm_dt - pre_dt).total_seconds() / 3600.0
        if adm_type == "planned" and diff_hours < float(payer_rulebook.get("planned_notice_hours_min", 48)):
            if time_add and not _is_missing_or_unreadable(time_add.get("timing_justification")):
                timing_msg = f"Planned pre-auth filed {diff_hours:.1f}h prior; clinical urgency justification signed by Duty Doctor."
            else:
                timing_ok = False
                timing_msg = f"Planned admission pre-auth filed only {diff_hours:.1f}h before admission (Cashless Everywhere requires >= 48h advance notice)."
        elif adm_type == "emergency":
            hours_after = (pre_dt - adm_dt).total_seconds() / 3600.0
            if hours_after > float(payer_rulebook.get("emergency_notice_hours_max", 15)):
                if time_add and not _is_missing_or_unreadable(time_add.get("timing_justification")):
                    timing_msg = f"Emergency pre-auth delay ({hours_after:.1f}h) explained by Duty Doctor."
                else:
                    timing_ok = False
                    timing_msg = f"Emergency pre-auth filed {hours_after:.1f}h after admission (exceeds 15h limit)."

    if timing_ok:
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-TIME-01",
                title=r_time["title"],
                clause_citation=r_time["clause_citation"],
                verdict="PASS",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding=timing_msg,
            )
        )
    else:
        penalty_points += int(r_time["weight"])
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-TIME-01",
                title=r_time["title"],
                clause_citation=r_time["clause_citation"],
                verdict="FAIL",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding=f"{timing_msg}{_comment_suffix('SYN-TIME-01')}",
                missing_proof="Clinical justification for urgent conversion / delayed pre-auth intimation",
                remediation_prompt="Document true emergency/clinical conversion reason for <48h pre-auth filing.",
                clinician_checklist_field="timing_justification",
            )
        )

    # --- 6. SYN-BILL-01: Bill Arithmetic, Non-Payables & Duplicates ---
    r_bill = rules_meta["SYN-BILL-01"]
    arith = validator.arithmetic
    non_pay_dec = parse_decimal(arith.non_payable_total_inr, "0.00")
    disc_dec = parse_decimal(arith.bill_discrepancy_inr, "0.00")
    bill_issues: list[str] = []
    if arith.has_arithmetic_mismatch:
        bill_issues.append(
            f"Itemized lines sum Rs. {arith.computed_itemized_sum_inr} != stated total Rs. {arith.stated_bill_grand_total_inr} (diff Rs. {arith.bill_discrepancy_inr})"
        )
    if arith.line_issues:
        bill_issues.append(f"{len(arith.line_issues)} line qty*unit mismatch(es)")
    if arith.duplicate_lines:
        bill_issues.append(f"Duplicate lines: {', '.join(arith.duplicate_lines)}")
    if arith.non_payable_items:
        bill_issues.append(f"Non-payable consumables: {', '.join(arith.non_payable_items)}")

    if not bill_issues:
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-BILL-01",
                title=r_bill["title"],
                clause_citation=r_bill["clause_citation"],
                verdict="PASS",
                severity="DEDUCTION_RISK",
                estimated_deduction_inr="0.00",
                finding=f"Itemized bill arithmetic verified exact (Rs. {arith.computed_itemized_sum_inr}); zero duplicate or non-payable items.",
            )
        )
    else:
        bill_ded = (non_pay_dec + disc_dec).quantize(Decimal("0.01"))
        total_deduction += bill_ded
        is_hard_mismatch = arith.has_arithmetic_mismatch or bool(arith.duplicate_lines)
        penalty_points += int(r_bill["weight"]) if is_hard_mismatch else max(6, int(r_bill["weight"]) // 2)
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-BILL-01",
                title=r_bill["title"],
                clause_citation=r_bill["clause_citation"],
                verdict="FAIL" if is_hard_mismatch else "WARN",
                severity="BLOCKING_QUERY" if is_hard_mismatch else "DEDUCTION_RISK",
                estimated_deduction_inr=f"{bill_ded:.2f}",
                finding=f"{'; '.join(bill_issues)}.{_comment_suffix('SYN-BILL-01')}",
                missing_proof="Reconciled itemized hospital invoice matching Claim.total",
                remediation_prompt="Reconcile itemized bill arithmetic and remove non-payable sundries before final submission.",
            )
        )

    # --- 7. SYN-DATE-01: Chronological & IST (+05:30) Timestamp Consistency ---
    r_date = rules_meta["SYN-DATE-01"]
    inv_dt, inv_z = _parse_dt_ist(extraction.invoice_timestamp_raw.value)
    dis_dt, dis_z = _parse_dt_ist(extraction.discharge_timestamp_raw.value)
    _, adm_z = _parse_dt_ist(extraction.admission_timestamp_raw.value)
    _, pre_z = _parse_dt_ist(extraction.preauth_filed_timestamp_raw.value)

    date_defects: list[str] = []
    if inv_z or dis_z or adm_z or pre_z:
        date_defects.append("Source document contains UTC 'Z' timestamp instead of IST +05:30 offset")
    if adm_dt and inv_dt and inv_dt.date() < adm_dt.date():
        date_defects.append(f"Invoice date ({inv_dt.date()}) precedes admission date ({adm_dt.date()})")
    if adm_dt and dis_dt and dis_dt < adm_dt:
        date_defects.append(f"Discharge timestamp ({dis_dt.isoformat()}) precedes admission ({adm_dt.isoformat()})")
    for lab in extraction.lab_results:
        lab_dt, lab_z = _parse_dt_ist(lab.reported_at_iso)
        if lab_z:
            date_defects.append(f"Lab '{lab.test_name}' uses UTC 'Z' timestamp")
        if dis_dt and lab_dt and lab_dt > dis_dt:
            date_defects.append(f"Lab '{lab.test_name}' dated after discharge ({lab_dt.isoformat()} > {dis_dt.isoformat()})")
    if not validator.layer1_passed:
        date_defects.extend(validator.errors)

    if not date_defects:
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-DATE-01",
                title=r_date["title"],
                clause_citation=r_date["clause_citation"],
                verdict="PASS",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding="All encounter, lab, and invoice dates are chronologically consistent in IST (+05:30).",
            )
        )
    else:
        penalty_points += int(r_date["weight"])
        verdicts.append(
            RuleVerdict(
                rule_id="SYN-DATE-01",
                title=r_date["title"],
                clause_citation=r_date["clause_citation"],
                verdict="FAIL",
                severity="BLOCKING_QUERY",
                estimated_deduction_inr="0.00",
                finding=f"Chronological / FHIR timestamp issues: {'; '.join(date_defects)}.{_comment_suffix('SYN-DATE-01')}",
                missing_proof="Corrected IST (+05:30) timestamps and chronologically valid invoice/lab dates",
                remediation_prompt="Correct billing/lab timestamp metadata to valid +05:30 IST dates within encounter window.",
            )
        )

    score = max(0, min(100, 100 - penalty_points))
    blocking_count = sum(1 for v in verdicts if v.verdict == "FAIL" and v.severity == "BLOCKING_QUERY")
    deduction_count = sum(1 for v in verdicts if v.verdict in {"WARN", "FAIL"} and v.severity == "DEDUCTION_RISK")
    advisory_count = sum(1 for v in verdicts if v.severity == "ADVISORY" and v.verdict != "PASS")

    return TPAAuditResult(
        readiness_score=score,
        blocking_query_count=blocking_count,
        deduction_risk_count=deduction_count,
        advisory_count=advisory_count,
        total_deduction_risk_inr=f"{total_deduction:.2f}",
        verdicts=verdicts,
        overall_tpa_stance=(
            agent3_notes.overall_tpa_stance
            if agent3_notes and agent3_notes.overall_tpa_stance
            else (
                "Clean pre-submission profile ready for NHCX sandbox."
                if blocking_count == 0
                else f"{blocking_count} blocking TPA query trigger(s) require clinical/billing resolution before NHCX dispatch."
            )
        ),
    )
