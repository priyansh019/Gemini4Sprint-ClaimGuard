"""Unit tests for NHCX FHIR R4 Builder, Layer-1 Validator, Decimal Math, Agent 2, & IRDAI SLA."""

from __future__ import annotations

import base64
import copy
import hashlib
from datetime import datetime, timedelta, timezone

from app.config import get_settings
from app.models import (
    BillLineItem,
    DiagnosisItem,
    DocumentRecord,
    EvidenceField,
    ExtractedClaimData,
    MedicationItem,
    VitalsRecord,
)
from app.services.agents import run_agent2_code_mapper
from app.services.fhir_builder import build_nhcx_claim_bundle
from app.services.fhir_validator import compute_decimal_arithmetic, validate_nhcx_bundle_layer1
from app.services.rules_engine import get_payer_rulebook
from app.services.sla import compute_sla_status

IST = timezone(timedelta(hours=5, minutes=30))


def _ev(val: str, doc_id: str = "doc-01") -> EvidenceField:
    return EvidenceField(value=val, source_doc_id=doc_id, source_page=1, exact_quote=val, confidence="high")


def _sample_extraction(
    stated_total: str = "42000.00",
    room_unit: str = "12000.00",
    room_total: str = "36000.00",
    include_nonpayable: bool = False,
    duplicate_line: bool = False,
) -> ExtractedClaimData:
    lines = [
        BillLineItem(
            line_no=1,
            description="ICU Intensive Care Stay",
            category="room_icu",
            quantity="3",
            unit_price_inr=room_unit,
            line_total_inr=room_total,
        ),
        BillLineItem(
            line_no=2,
            description="Specialist Intensivist Consultation",
            category="consultation",
            quantity="3",
            unit_price_inr="2000.00",
            line_total_inr="6000.00",
        ),
    ]
    if include_nonpayable:
        lines.append(
            BillLineItem(
                line_no=3,
                description="Disposable Gloves & Admission Kit",
                category="consumable",
                quantity="1",
                unit_price_inr="1500.00",
                line_total_inr="1500.00",
                is_non_payable_suspected=True,
            )
        )
    if duplicate_line:
        lines.append(
            BillLineItem(
                line_no=4,
                description="Specialist Intensivist Consultation",
                category="consultation",
                quantity="3",
                unit_price_inr="2000.00",
                line_total_inr="6000.00",
            )
        )

    return ExtractedClaimData(
        patient_synthetic_name=_ev("Arjun Verma (Synthetic)"),
        patient_synthetic_id=_ev("SYN-PAT-1001"),
        patient_age_years=_ev("64"),
        patient_gender=_ev("male"),
        policy_number=_ev("SYN-POL-001"),
        practitioner_name=_ev("Dr. Arvind Kulkarni"),
        practitioner_reg_id=_ev("NMC-SYN-51209"),
        admission_timestamp_raw=_ev("2026-12-18T08:15:00+05:30"),
        discharge_timestamp_raw=_ev("missing"),
        preauth_filed_timestamp_raw=_ev("2026-12-18T09:10:00+05:30"),
        invoice_timestamp_raw=_ev("2026-12-18T10:30:00+05:30"),
        diagnoses=[DiagnosisItem(text="Urosepsis")],
        vitals=VitalsRecord(spo2_percent=_ev("87%"), sofa_score=_ev("7")),
        room_type=_ev("ICU"),
        icu_days=3,
        ward_days=0,
        medications=[MedicationItem(name="Inj. Meropenem", dose_route="1g IV", is_high_cost_or_restricted=True, justification_present=True)],
        bill_lines=lines,
        stated_bill_grand_total_inr=_ev(stated_total),
        clinical_summary_factual="Urosepsis admitted to ICU.",
    )


def _sample_docs(sample_png_bytes: bytes, sample_pdf_bytes: bytes) -> tuple[list[DocumentRecord], dict[str, bytes]]:
    d1 = DocumentRecord(
        doc_id="doc-01",
        claim_id="CG-TEST-01",
        slot="admission_note",
        filename="note.png",
        mime_type="image/png",
        size_bytes=len(sample_png_bytes),
        sha256=hashlib.sha256(sample_png_bytes).hexdigest(),
        gcs_uri="gs://bucket/note.png",
        precheck_passed=True,
        single_base64_verified=True,
        uploaded_by_role="billing_desk",
        uploaded_at="2026-12-18T09:10:00+05:30",
    )
    d2 = DocumentRecord(
        doc_id="doc-02",
        claim_id="CG-TEST-01",
        slot="itemized_bill",
        filename="bill.pdf",
        mime_type="application/pdf",
        size_bytes=len(sample_pdf_bytes),
        sha256=hashlib.sha256(sample_pdf_bytes).hexdigest(),
        gcs_uri="gs://bucket/bill.pdf",
        precheck_passed=True,
        single_base64_verified=True,
        uploaded_by_role="billing_desk",
        uploaded_at="2026-12-18T09:12:00+05:30",
    )
    return [d1, d2], {"doc-01": sample_png_bytes, "doc-02": sample_pdf_bytes}


def test_agent2_normalizes_claim_use_and_never_fabricates(sample_png_bytes: bytes, sample_pdf_bytes: bytes) -> None:
    ext = _sample_extraction()
    docs, _ = _sample_docs(sample_png_bytes, sample_pdf_bytes)

    m1, _, _, _ = run_agent2_code_mapper("pre-auth", ext, docs, use_llm_disambiguation=False)
    assert m1.claim_use == "preauthorization"
    assert m1.claim_use_normalized_from == "pre-auth"
    assert m1.diagnoses[0].icd10_code == "A41.9"

    m2, _, _, _ = run_agent2_code_mapper("pre-det", ext, docs, use_llm_disambiguation=False)
    assert m2.claim_use == "predetermination"


def test_fhir_builder_and_layer1_validator_positive_and_negative(sample_png_bytes: bytes, sample_pdf_bytes: bytes) -> None:
    settings = get_settings()
    ext = _sample_extraction()
    docs, bytes_map = _sample_docs(sample_png_bytes, sample_pdf_bytes)
    mapping, _, _, _ = run_agent2_code_mapper("preauthorization", ext, docs, use_llm_disambiguation=False)
    rulebook = get_payer_rulebook("SYN-PAYER-STAR-01")
    claim_meta = {
        "claim_id": "CG-TEST-01",
        "claim_number": "NHCX-TEST-01",
        "payer_id": "SYN-PAYER-STAR-01",
        "payer_name": rulebook["payer_name"],
        "admission_type": "emergency",
        "hospital_hfr_id": settings.hospital_hfr_id,
    }

    bundle = build_nhcx_claim_bundle("CG-TEST-01", claim_meta, ext, mapping, docs, bytes_map)
    rep = validate_nhcx_bundle_layer1(bundle, settings.hospital_hfr_id, ext, rulebook)
    assert rep.layer1_passed is True, rep.errors
    assert rep.error_count == 0
    assert rep.layer2_enabled is False

    # CHK-01 negative: wrong Bundle.type + entry.request
    b1 = copy.deepcopy(bundle)
    b1["type"] = "transaction"
    b1["entry"][0]["request"] = {"method": "POST", "url": "Claim"}
    assert validate_nhcx_bundle_layer1(b1, settings.hospital_hfr_id, ext, rulebook).layer1_passed is False

    # CHK-03 negative: invalid Claim.use
    b3 = copy.deepcopy(bundle)
    b3["entry"][0]["resource"]["use"] = "pre-auth"
    assert validate_nhcx_bundle_layer1(b3, settings.hospital_hfr_id, ext, rulebook).layer1_passed is False

    # CHK-04 negative: dangling urn:uuid reference
    b4 = copy.deepcopy(bundle)
    b4["entry"][0]["resource"]["patient"]["reference"] = "urn:uuid:00000000-0000-0000-0000-000000000000"
    assert validate_nhcx_bundle_layer1(b4, settings.hospital_hfr_id, ext, rulebook).layer1_passed is False

    # CHK-05 negative: UTC Z timestamp rejected
    b5 = copy.deepcopy(bundle)
    b5["timestamp"] = "2026-12-18T08:00:00Z"
    assert validate_nhcx_bundle_layer1(b5, settings.hospital_hfr_id, ext, rulebook).layer1_passed is False

    # CHK-06 negative: HFR mismatch rejected
    assert validate_nhcx_bundle_layer1(bundle, "IN-WRONG-HFR", ext, rulebook).layer1_passed is False

    # CHK-07 negative: 0-based sequence rejected
    b7 = copy.deepcopy(bundle)
    b7["entry"][0]["resource"]["item"][0]["diagnosisSequence"] = [0]
    assert validate_nhcx_bundle_layer1(b7, settings.hospital_hfr_id, ext, rulebook).layer1_passed is False

    # CHK-09 negative: double-base64 attachment detected
    b9 = copy.deepcopy(bundle)
    for e in b9["entry"]:
        if e["resource"]["resourceType"] == "DocumentReference":
            inner_b64 = base64.b64encode(b"JVBERi0xLjQK").decode("ascii")
            e["resource"]["content"][0]["attachment"]["data"] = inner_b64
            break
    assert validate_nhcx_bundle_layer1(b9, settings.hospital_hfr_id, ext, rulebook).layer1_passed is False

    # CHK-10 negative: Claim.total mismatch detected
    b10 = copy.deepcopy(bundle)
    b10["entry"][0]["resource"]["total"]["value"] = 99999.00
    assert validate_nhcx_bundle_layer1(b10, settings.hospital_hfr_id, ext, rulebook).layer1_passed is False


def test_decimal_arithmetic_mismatch_duplicates_nonpayables_and_room_cap() -> None:
    ext = _sample_extraction(
        stated_total="40000.00",
        room_unit="9500.00",
        room_total="28500.00",
        include_nonpayable=True,
        duplicate_line=True,
    )
    # Mark line 1 as room_ward so room sub-limit check engages
    ext.bill_lines[0].category = "room_ward"
    ext.bill_lines[0].description = "Deluxe Single AC Room"
    ext.icu_days = 0
    ext.ward_days = 3

    rulebook = get_payer_rulebook("SYN-PAYER-STAR-01")  # cap 5000.00
    arith = compute_decimal_arithmetic(ext, rulebook)
    # 28500 + 6000 + 1500 + 6000 = 42000.00
    assert arith.computed_itemized_sum_inr == "42000.00"
    assert arith.stated_bill_grand_total_inr == "40000.00"
    assert arith.bill_discrepancy_inr == "2000.00"
    assert arith.has_arithmetic_mismatch is True
    assert len(arith.duplicate_lines) == 1
    assert arith.non_payable_total_inr == "1500.00"
    assert arith.room_rent_per_day_inr == "9500.00"


def test_irdai_sla_clock_states() -> None:
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=IST)
    green = compute_sla_status(
        {"claim_use": "preauthorization", "sla_window_minutes": 60, "hospital_intake_at": (now - timedelta(minutes=20)).isoformat()},
        now=now,
    )
    assert green["badge_color"] == "green" and green["remaining_minutes"] == 40

    amber = compute_sla_status(
        {"claim_use": "preauthorization", "sla_window_minutes": 60, "hospital_intake_at": (now - timedelta(minutes=50)).isoformat()},
        now=now,
    )
    assert amber["badge_color"] == "amber" and amber["remaining_minutes"] == 10

    red = compute_sla_status(
        {"claim_use": "claim", "sla_window_minutes": 180, "hospital_intake_at": (now - timedelta(minutes=195)).isoformat()},
        now=now,
    )
    assert red["badge_color"] == "red" and red["remaining_minutes"] == 0
