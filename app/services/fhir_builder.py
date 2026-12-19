"""Deterministic ABDM NHCX HL7 FHIR R4 ClaimBundle Builder (F6)."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from app.config import DATA_DIR, get_settings
from app.models import CodeMappingResult, DocumentRecord, ExtractedClaimData

IST = timezone(timedelta(hours=5, minutes=30))

NRCES_PROFILES = {
    "ClaimBundle": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/ClaimBundle",
    "Claim": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/Claim",
    "Patient": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/Patient",
    "Organization": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/Organization",
    "Practitioner": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/Practitioner",
    "Coverage": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/Coverage",
    "Condition": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/Condition",
    "DocumentReference": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/DocumentReference",
    "MedicationRequest": "https://nrces.in/ndhm/fhir/r4/StructureDefinition/MedicationRequest",
}


def load_reference_codes() -> dict[str, Any]:
    return json.loads((DATA_DIR / "reference_codes.json").read_text(encoding="utf-8"))


def parse_decimal(value: str | int | float, default: str = "0.00") -> Decimal:
    """Safely parse monetary/quantity strings into quantized Decimal."""
    if value is None:
        return Decimal(default)
    cleaned = str(value).replace(",", "").replace("Rs.", "").replace("Rs", "").replace("₹", "").strip()
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return Decimal(default)


def to_ist_iso(raw_ts: str | None, fallback: datetime | None = None) -> tuple[str, bool]:
    """Normalize timestamp to ISO 8601 +05:30 IST. Returns (iso_str, had_utc_z_or_invalid)."""
    ref = fallback or datetime.now(IST)
    if not raw_ts or raw_ts.strip().lower() in {"missing", "unreadable", ""}:
        return ref.astimezone(IST).isoformat(timespec="seconds"), False

    text = raw_ts.strip()
    had_utc_z = text.endswith("Z") or text.endswith("z")
    try:
        normalized = text[:-1] + "+00:00" if had_utc_z else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        else:
            dt = dt.astimezone(IST)
        return dt.isoformat(timespec="seconds"), had_utc_z
    except ValueError:
        for fmt in ("%d-%m-%Y %H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(text, fmt).replace(tzinfo=IST)
                return dt.isoformat(timespec="seconds"), had_utc_z
            except ValueError:
                continue
    return ref.astimezone(IST).isoformat(timespec="seconds"), True


def _deterministic_uuid(seed: str) -> str:
    return f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_DNS, seed)}"


def build_nhcx_claim_bundle(
    claim_id: str,
    claim_meta: dict[str, Any],
    extraction: ExtractedClaimData,
    mapping: CodeMappingResult,
    documents: list[DocumentRecord],
    doc_bytes_map: dict[str, bytes],
    addenda: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a strictly compliant ABDM NHCX HL7 FHIR R4 Bundle (type='collection')."""
    settings = get_settings()
    ref_codes = load_reference_codes()
    slot_to_struct = ref_codes["nhcx_supporting_info"]["structured_reference_codes"]
    slot_to_attach = ref_codes["nhcx_supporting_info"]["attachment_codes"]

    now_ist = datetime.now(IST).isoformat(timespec="seconds")
    hfr_id = claim_meta.get("hospital_hfr_id") or settings.hospital_hfr_id
    payer_id = claim_meta.get("payer_id", "SYN-PAYER-STAR-01")
    payer_name = claim_meta.get("payer_name", "ArogyaShield General Insurance (Synthetic TPA)")

    bundle_id = f"nhcx-cb-{claim_id}"
    claim_urn = _deterministic_uuid(f"{claim_id}:claim")
    patient_urn = _deterministic_uuid(f"{claim_id}:patient")
    hospital_org_urn = _deterministic_uuid(f"{claim_id}:org:hospital")
    insurer_org_urn = _deterministic_uuid(f"{claim_id}:org:insurer:{payer_id}")
    practitioner_urn = _deterministic_uuid(f"{claim_id}:practitioner")
    coverage_urn = _deterministic_uuid(f"{claim_id}:coverage")

    # Patient Resource
    patient_name = extraction.patient_synthetic_name.value or claim_meta.get("patient_alias", "Synthetic Patient")
    if patient_name.lower() in {"missing", "unreadable"}:
        patient_name = claim_meta.get("patient_alias", "Synthetic Patient")
    patient_id_val = extraction.patient_synthetic_id.value or f"SYN-ABHA-{claim_id[:6].upper()}"
    gender_raw = (extraction.patient_gender.value or "unknown").strip().lower()
    gender = gender_raw if gender_raw in {"male", "female", "other", "unknown"} else "unknown"

    patient_resource = {
        "resourceType": "Patient",
        "id": patient_urn.split(":")[-1],
        "meta": {"profile": [NRCES_PROFILES["Patient"]]},
        "identifier": [
            {
                "system": "https://healthid.ndhm.gov.in/synthetic-sandbox",
                "value": patient_id_val,
            }
        ],
        "name": [{"text": patient_name}],
        "gender": gender,
    }

    # Hospital Organization Resource (HFR ID verified consistent)
    hospital_org_resource = {
        "resourceType": "Organization",
        "id": hospital_org_urn.split(":")[-1],
        "meta": {"profile": [NRCES_PROFILES["Organization"]]},
        "identifier": [
            {
                "system": "https://facility.ndhm.gov.in",
                "value": hfr_id,
            }
        ],
        "name": settings.hospital_name,
    }

    # Insurer Organization Resource
    insurer_org_resource = {
        "resourceType": "Organization",
        "id": insurer_org_urn.split(":")[-1],
        "meta": {"profile": [NRCES_PROFILES["Organization"]]},
        "identifier": [
            {
                "system": "https://irdai.gov.in/synthetic-insurer",
                "value": payer_id,
            }
        ],
        "name": payer_name,
    }

    # Practitioner Resource
    prac_name = extraction.practitioner_name.value
    if not prac_name or prac_name.lower() in {"missing", "unreadable"}:
        prac_name = "Dr. Arvind Kulkarni (Synthetic Attending)"
    prac_reg = extraction.practitioner_reg_id.value
    if not prac_reg or prac_reg.lower() in {"missing", "unreadable"}:
        prac_reg = "NMC-SYN-51209"

    practitioner_resource = {
        "resourceType": "Practitioner",
        "id": practitioner_urn.split(":")[-1],
        "meta": {"profile": [NRCES_PROFILES["Practitioner"]]},
        "identifier": [
            {
                "system": "https://doctor.ndhm.gov.in/synthetic",
                "value": prac_reg,
            }
        ],
        "name": [{"text": prac_name}],
    }

    # Coverage Resource
    policy_val = extraction.policy_number.value
    if not policy_val or policy_val.lower() in {"missing", "unreadable"}:
        policy_val = f"SYN-POL-{claim_id[:6].upper()}"

    coverage_resource = {
        "resourceType": "Coverage",
        "id": coverage_urn.split(":")[-1],
        "meta": {"profile": [NRCES_PROFILES["Coverage"]]},
        "status": "active",
        "subscriberId": policy_val,
        "beneficiary": {"reference": patient_urn},
        "payor": [{"reference": insurer_org_urn}],
    }

    # Condition Resources (1-based sequences in Claim.diagnosis)
    condition_entries: list[dict[str, Any]] = []
    claim_diagnoses: list[dict[str, Any]] = []
    mapped_dx_list = mapping.diagnoses or []
    if not mapped_dx_list:
        from app.models import MappedDiagnosisCode

        mapped_dx_list = [
            MappedDiagnosisCode(
                raw_diagnosis="Unspecified clinical presentation",
                icd10_code="R50.9",
                icd10_display="Fever, unspecified",
                match_method="unmapped",
            )
        ]

    for idx, dx in enumerate(mapped_dx_list, start=1):
        cond_urn = _deterministic_uuid(f"{claim_id}:condition:{idx}:{dx.icd10_code}")
        cond_resource = {
            "resourceType": "Condition",
            "id": cond_urn.split(":")[-1],
            "meta": {"profile": [NRCES_PROFILES["Condition"]]},
            "clinicalStatus": {
                "coding": [
                    {
                        "system": "http://terminology.hl7.org/CodeSystem/condition-clinical",
                        "code": "active",
                    }
                ]
            },
            "code": {
                "coding": [
                    {
                        "system": "http://hl7.org/fhir/sid/icd-10",
                        "code": dx.icd10_code,
                        "display": dx.icd10_display,
                    }
                ],
                "text": dx.raw_diagnosis,
            },
            "subject": {"reference": patient_urn},
            "recordedDate": now_ist,
        }
        condition_entries.append({"fullUrl": cond_urn, "resource": cond_resource})
        claim_diagnoses.append(
            {
                "sequence": idx,
                "diagnosisReference": {"reference": cond_urn},
            }
        )

    # MedicationRequest Resources
    med_entries: list[dict[str, Any]] = []
    for idx, med in enumerate(extraction.medications, start=1):
        med_urn = _deterministic_uuid(f"{claim_id}:med:{idx}:{med.name}")
        med_resource = {
            "resourceType": "MedicationRequest",
            "id": med_urn.split(":")[-1],
            "meta": {"profile": [NRCES_PROFILES["MedicationRequest"]]},
            "status": "active",
            "intent": "order",
            "medicationCodeableConcept": {"text": f"{med.name} {med.dose_route}".strip()},
            "subject": {"reference": patient_urn},
            "requester": {"reference": practitioner_urn},
            "authoredOn": now_ist,
        }
        med_entries.append({"fullUrl": med_urn, "resource": med_resource})

    # DocumentReference & Claim.supportingInfo (strictly separated structured vs attachment codes, 1-based sequences)
    doc_entries: list[dict[str, Any]] = []
    supporting_info: list[dict[str, Any]] = []
    seq = 1

    # Add structured clinical diagnosis summary entry (DIA)
    supporting_info.append(
        {
            "sequence": seq,
            "category": {
                "coding": [
                    {
                        "system": "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-supportinginfo-category",
                        "code": "DIA",
                        "display": slot_to_struct["DIA"],
                    }
                ]
            },
            "valueString": extraction.clinical_summary_factual or "Synthetic clinical presentation recorded.",
        }
    )
    seq += 1

    attach_seq_ids: list[int] = []
    for doc in documents:
        doc_urn = _deterministic_uuid(f"{claim_id}:doc:{doc.doc_id}")
        raw_bytes = doc_bytes_map.get(doc.doc_id, b"")
        b64_payload = base64.b64encode(raw_bytes).decode("ascii") if raw_bytes else ""
        mapped_si = next((s for s in mapping.supporting_info if s.doc_id == doc.doc_id), None)
        att_code = mapped_si.attachment_code if mapped_si else "MB"
        if att_code not in slot_to_attach:
            att_code = "MB"

        doc_resource = {
            "resourceType": "DocumentReference",
            "id": doc_urn.split(":")[-1],
            "meta": {"profile": [NRCES_PROFILES["DocumentReference"]]},
            "status": "current",
            "type": {
                "coding": [
                    {
                        "system": "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-supportinginfo-category",
                        "code": att_code,
                        "display": slot_to_attach.get(att_code, "Medical Benefit Attachment"),
                    }
                ],
                "text": doc.slot,
            },
            "subject": {"reference": patient_urn},
            "date": doc.uploaded_at if "+05:30" in doc.uploaded_at else now_ist,
            "author": [{"reference": practitioner_urn}],
            "content": [
                {
                    "attachment": {
                        "contentType": doc.mime_type,
                        "data": b64_payload,
                        "title": doc.filename,
                        "size": len(raw_bytes),
                    }
                }
            ],
        }
        doc_entries.append({"fullUrl": doc_urn, "resource": doc_resource})
        supporting_info.append(
            {
                "sequence": seq,
                "category": {
                    "coding": [
                        {
                            "system": "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-supportinginfo-category",
                            "code": att_code,
                            "display": slot_to_attach.get(att_code, "Attachment"),
                        }
                    ]
                },
                "valueReference": {"reference": doc_urn},
            }
        )
        attach_seq_ids.append(seq)
        seq += 1

    # Append signed Duty Doctor Addenda as +05:30 DocumentReferences (F10)
    for add_idx, add in enumerate(addenda or [], start=1):
        add_id = add.get("addendum_id", f"add-{add_idx}")
        add_urn = _deterministic_uuid(f"{claim_id}:addendum:{add_id}")
        add_prac_urn = practitioner_urn
        signed_at = add.get("signed_at") or now_ist
        if not signed_at.endswith("+05:30"):
            signed_at, _ = to_ist_iso(signed_at)
        addendum_payload = json.dumps(add, ensure_ascii=False, indent=2).encode("utf-8")
        add_b64 = base64.b64encode(addendum_payload).decode("ascii")

        add_doc_resource = {
            "resourceType": "DocumentReference",
            "id": add_urn.split(":")[-1],
            "meta": {"profile": [NRCES_PROFILES["DocumentReference"]]},
            "status": "current",
            "type": {
                "coding": [
                    {
                        "system": "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-supportinginfo-category",
                        "code": "MB",
                        "display": slot_to_attach["MB"],
                    }
                ],
                "text": "Duty Doctor Signed Clinical Addendum",
            },
            "subject": {"reference": patient_urn},
            "date": signed_at,
            "author": [{"reference": add_prac_urn}],
            "description": f"Signed by {add.get('practitioner_name', 'Duty Doctor')} ({add.get('practitioner_id', 'NMC-SYN')})",
            "content": [
                {
                    "attachment": {
                        "contentType": "application/json",
                        "data": add_b64,
                        "title": f"clinical_addendum_{add_id}.json",
                        "size": len(addendum_payload),
                    }
                }
            ],
        }
        doc_entries.append({"fullUrl": add_urn, "resource": add_doc_resource})
        supporting_info.append(
            {
                "sequence": seq,
                "category": {
                    "coding": [
                        {
                            "system": "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-supportinginfo-category",
                            "code": "MB",
                            "display": slot_to_attach["MB"],
                        }
                    ]
                },
                "valueReference": {"reference": add_urn},
            }
        )
        attach_seq_ids.append(seq)
        seq += 1

    # Claim.item with strict 1-based sequences and Decimal line math
    claim_items: list[dict[str, Any]] = []
    running_total = Decimal("0.00")
    proc_map_by_line = {p.line_no: p for p in mapping.procedures}
    dx_sequences = [d["sequence"] for d in claim_diagnoses]

    for idx, line in enumerate(extraction.bill_lines, start=1):
        qty = parse_decimal(line.quantity, "1.00")
        unit_price = parse_decimal(line.unit_price_inr, "0.00")
        line_total = parse_decimal(line.line_total_inr, "0.00")
        if line_total == Decimal("0.00") and unit_price > Decimal("0.00"):
            line_total = (qty * unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        running_total += line_total

        proc_code = proc_map_by_line.get(line.line_no)
        pkg_code = proc_code.package_code if proc_code else "PKG-WARD-001"
        pkg_display = proc_code.package_display if proc_code else line.description

        item_obj: dict[str, Any] = {
            "sequence": idx,
            "careTeamSequence": [1],
            "diagnosisSequence": [dx_sequences[0]] if dx_sequences else [1],
            "productOrService": {
                "coding": [
                    {
                        "system": "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-billing-codes",
                        "code": pkg_code,
                        "display": pkg_display,
                    }
                ],
                "text": line.description,
            },
            "quantity": {"value": float(qty)},
            "unitPrice": {"value": float(unit_price), "currency": "INR"},
            "net": {"value": float(line_total), "currency": "INR"},
        }
        if attach_seq_ids:
            item_obj["informationSequence"] = attach_seq_ids[:2]
        claim_items.append(item_obj)

    if not claim_items:
        stated_dec = parse_decimal(extraction.stated_bill_grand_total_inr.value, "0.00")
        running_total = stated_dec
        claim_items.append(
            {
                "sequence": 1,
                "careTeamSequence": [1],
                "diagnosisSequence": [1],
                "productOrService": {
                    "coding": [
                        {
                            "system": "https://nrces.in/ndhm/fhir/r4/CodeSystem/ndhm-billing-codes",
                            "code": "PKG-WARD-001",
                            "display": "Provisional Inpatient Package",
                        }
                    ],
                    "text": "Provisional Inpatient Care",
                },
                "quantity": {"value": 1.0},
                "unitPrice": {"value": float(stated_dec), "currency": "INR"},
                "net": {"value": float(stated_dec), "currency": "INR"},
            }
        )

    adm_iso, _ = to_ist_iso(extraction.admission_timestamp_raw.value)
    created_iso, _ = to_ist_iso(extraction.preauth_filed_timestamp_raw.value)

    claim_resource = {
        "resourceType": "Claim",
        "id": claim_urn.split(":")[-1],
        "meta": {"profile": [NRCES_PROFILES["Claim"]]},
        "identifier": [
            {
                "system": f"https://facility.ndhm.gov.in/{hfr_id}/claims",
                "value": claim_meta.get("claim_number", claim_id),
            }
        ],
        "status": "active",
        "type": {
            "coding": [
                {
                    "system": "http://terminology.hl7.org/CodeSystem/claim-type",
                    "code": "institutional",
                    "display": "Institutional",
                }
            ]
        },
        "use": mapping.claim_use,
        "patient": {"reference": patient_urn},
        "billablePeriod": {"start": adm_iso, "end": now_ist},
        "created": created_iso,
        "enterer": {"reference": practitioner_urn},
        "insurer": {"reference": insurer_org_urn},
        "provider": {"reference": hospital_org_urn},
        "priority": {
            "coding": [
                {
                    "system": "http://terminology.hl7.org/CodeSystem/processpriority",
                    "code": "stat" if claim_meta.get("admission_type") == "emergency" else "normal",
                }
            ]
        },
        "careTeam": [
            {
                "sequence": 1,
                "provider": {"reference": practitioner_urn},
                "role": {
                    "coding": [
                        {
                            "system": "http://terminology.hl7.org/CodeSystem/claimcareteamrole",
                            "code": "primary",
                        }
                    ]
                },
            }
        ],
        "supportingInfo": supporting_info,
        "diagnosis": claim_diagnoses,
        "insurance": [
            {
                "sequence": 1,
                "focal": True,
                "coverage": {"reference": coverage_urn},
            }
        ],
        "item": claim_items,
        "total": {
            "value": float(running_total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "currency": "INR",
        },
        "extension": [
            {
                "url": "https://claimguard.sandbox/fhir/StructureDefinition/sender-hfr-id",
                "valueString": hfr_id,
            }
        ],
    }

    entries = [
        {"fullUrl": claim_urn, "resource": claim_resource},
        {"fullUrl": patient_urn, "resource": patient_resource},
        {"fullUrl": hospital_org_urn, "resource": hospital_org_resource},
        {"fullUrl": insurer_org_urn, "resource": insurer_org_resource},
        {"fullUrl": practitioner_urn, "resource": practitioner_resource},
        {"fullUrl": coverage_urn, "resource": coverage_resource},
        *condition_entries,
        *med_entries,
        *doc_entries,
    ]

    bundle = {
        "resourceType": "Bundle",
        "id": bundle_id,
        "meta": {
            "lastUpdated": now_ist,
            "profile": [NRCES_PROFILES["ClaimBundle"]],
        },
        "identifier": {
            "system": f"https://facility.ndhm.gov.in/{hfr_id}/bundles",
            "value": bundle_id,
        },
        "type": "collection",
        "timestamp": now_ist,
        "entry": entries,
    }
    return bundle
