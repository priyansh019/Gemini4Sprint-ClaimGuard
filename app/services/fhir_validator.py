"""Two-Layer Deterministic NHCX FHIR R4 & Decimal Billing Arithmetic Validator (F7)."""

from __future__ import annotations

import base64
import binascii
import re
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from app.config import get_settings
from app.models import (
    ArithmeticLineIssue,
    ArithmeticSummary,
    ExtractedClaimData,
    ValidatorCheckItem,
    ValidatorReport,
)
from app.services.fhir_builder import NRCES_PROFILES, load_reference_codes, parse_decimal

ISO_IST_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\+05:30$")
ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T.*Z$", re.IGNORECASE)


def _walk_references_and_timestamps(
    node: Any, path: str, refs: list[tuple[str, str]], timestamps: list[tuple[str, str]]
) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            cur_path = f"{path}.{k}"
            if k == "reference" and isinstance(v, str):
                refs.append((cur_path, v))
            elif k in {"timestamp", "lastUpdated", "created", "date", "recordedDate", "authoredOn", "start", "end"} and isinstance(v, str):
                timestamps.append((cur_path, v))
            else:
                _walk_references_and_timestamps(v, cur_path, refs, timestamps)
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _walk_references_and_timestamps(item, f"{path}[{idx}]", refs, timestamps)


def compute_decimal_arithmetic(
    extraction: ExtractedClaimData,
    payer_rulebook: dict[str, Any],
) -> ArithmeticSummary:
    """Compute exact Python Decimal itemized billing sums, duplicates, non-payables, and room sub-limit risk."""
    ref_codes = load_reference_codes()
    non_payable_kws: list[str] = [k.lower() for k in ref_codes.get("non_payable_keywords", [])]

    computed_sum = Decimal("0.00")
    non_payable_total = Decimal("0.00")
    non_payable_items: list[str] = []
    line_issues: list[ArithmeticLineIssue] = []
    seen_sig: Counter[tuple[str, str]] = Counter()
    duplicate_lines: list[str] = []

    room_per_day = Decimal("0.00")
    room_days = max(1, extraction.icu_days + extraction.ward_days)
    room_total_billed = Decimal("0.00")

    for line in extraction.bill_lines:
        qty = parse_decimal(line.quantity, "1.00")
        unit = parse_decimal(line.unit_price_inr, "0.00")
        net = parse_decimal(line.line_total_inr, "0.00")

        expected_net = (qty * unit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if unit > Decimal("0.00") and net > Decimal("0.00") and abs(expected_net - net) > Decimal("1.00"):
            line_issues.append(
                ArithmeticLineIssue(
                    line_no=line.line_no,
                    description=line.description,
                    issue=f"qty({qty}) x unit({unit}) = {expected_net} != line_total({net})",
                )
            )
        effective_net = net if net > Decimal("0.00") else expected_net
        computed_sum += effective_net

        desc_lower = line.description.lower()
        sig = (desc_lower.strip(), str(effective_net))
        seen_sig[sig] += 1
        if seen_sig[sig] == 2:
            duplicate_lines.append(f"{line.description} (Rs. {effective_net})")

        if (
            line.category == "consumable"
            or line.is_non_payable_suspected
            or any(kw in desc_lower for kw in non_payable_kws)
        ):
            non_payable_total += effective_net
            non_payable_items.append(f"{line.description} (Rs. {effective_net})")

        if line.category in {"room_ward", "room_icu"} or "room" in desc_lower or "deluxe" in desc_lower:
            if "deluxe" in desc_lower or "single ac" in desc_lower or "suite" in desc_lower or line.category == "room_ward":
                room_total_billed += effective_net
                if unit > room_per_day:
                    room_per_day = unit

    if room_per_day == Decimal("0.00") and room_total_billed > Decimal("0.00"):
        room_per_day = (room_total_billed / Decimal(room_days)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    stated_total = parse_decimal(extraction.stated_bill_grand_total_inr.value, "0.00")
    quote_txt = extraction.stated_bill_grand_total_inr.exact_quote or ""
    quote_match = re.search(r"(?:Rs\.?|INR|₹)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", quote_txt, re.IGNORECASE)
    if quote_match:
        quoted_dec = parse_decimal(quote_match.group(1), "0.00")
        if quoted_dec > Decimal("0.00") and quoted_dec != stated_total:
            stated_total = quoted_dec
    if stated_total == Decimal("0.00"):
        stated_total = computed_sum
    discrepancy = abs(computed_sum - stated_total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    has_mismatch = discrepancy > Decimal("1.00")

    room_cap = parse_decimal(payer_rulebook.get("room_rent_cap_per_day_inr", "5000.00"), "5000.00")
    excess_ratio = Decimal("0.00")
    room_deduction = Decimal("0.00")
    if room_per_day > room_cap and room_cap > Decimal("0.00"):
        excess_ratio = ((room_per_day - room_cap) / room_per_day).quantize(Decimal("0.04"), rounding=ROUND_HALF_UP)
        associated_charges = sum(
            (
                parse_decimal(l.line_total_inr, "0.00")
                for l in extraction.bill_lines
                if l.category in {"procedure_ot", "consultation", "room_ward"}
            ),
            Decimal("0.00"),
        )
        room_deduction = (associated_charges * excess_ratio).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    est_deduction = (non_payable_total + discrepancy + room_deduction).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return ArithmeticSummary(
        computed_itemized_sum_inr=f"{computed_sum:.2f}",
        stated_bill_grand_total_inr=f"{stated_total:.2f}",
        bill_discrepancy_inr=f"{discrepancy:.2f}",
        has_arithmetic_mismatch=has_mismatch,
        duplicate_lines=duplicate_lines,
        non_payable_items=non_payable_items,
        non_payable_total_inr=f"{non_payable_total:.2f}",
        room_rent_per_day_inr=f"{room_per_day:.2f}",
        room_rent_cap_inr=f"{room_cap:.2f}",
        room_rent_excess_ratio=f"{excess_ratio:.4f}",
        estimated_deduction_risk_inr=f"{est_deduction:.2f}",
        line_issues=line_issues,
    )


def validate_nhcx_bundle_layer1(
    bundle: dict[str, Any],
    expected_hfr_id: str,
    extraction: ExtractedClaimData,
    payer_rulebook: dict[str, Any],
) -> ValidatorReport:
    """Pure-Python Layer-1 ABDM NHCX FHIR R4 & Decimal Arithmetic Validator ($0)."""
    settings = get_settings()
    ref_codes = load_reference_codes()
    valid_claim_uses = set(ref_codes["valid_claim_use"])
    struct_codes = set(ref_codes["nhcx_supporting_info"]["structured_reference_codes"].keys())
    attach_codes = set(ref_codes["nhcx_supporting_info"]["attachment_codes"].keys())

    checks: list[ValidatorCheckItem] = []
    errors: list[str] = []
    warnings: list[str] = []

    entries = bundle.get("entry") or []
    full_urls = {e.get("fullUrl") for e in entries if e.get("fullUrl")}

    # CHK-01: Bundle.type == "collection" and zero entry.request/response
    bad_req = [
        i for i, e in enumerate(entries) if "request" in e or "response" in e
    ]
    chk1_ok = bundle.get("resourceType") == "Bundle" and bundle.get("type") == "collection" and not bad_req
    if not chk1_ok:
        errors.append("Bundle.type must be 'collection' without entry.request or entry.response.")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-01",
            name="Bundle.type == 'collection'",
            passed=chk1_ok,
            details="Verified Bundle.type='collection' and no transaction request/response keys."
            if chk1_ok
            else f"Invalid bundle type '{bundle.get('type')}' or transaction entries {bad_req}.",
        )
    )

    # CHK-02: NRCeS meta.profile checks
    missing_profiles: list[str] = []
    bundle_profiles = (bundle.get("meta") or {}).get("profile") or []
    if NRCES_PROFILES["ClaimBundle"] not in bundle_profiles:
        missing_profiles.append("Bundle")
    for idx, e in enumerate(entries):
        res = e.get("resource") or {}
        rt = res.get("resourceType", "Unknown")
        if rt in NRCES_PROFILES:
            profs = (res.get("meta") or {}).get("profile") or []
            if NRCES_PROFILES[rt] not in profs:
                missing_profiles.append(f"{rt}[{idx}]")
    chk2_ok = len(missing_profiles) == 0
    if not chk2_ok:
        errors.append(f"Missing NRCeS meta.profile on: {', '.join(missing_profiles)}")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-02",
            name="NRCeS Profile Tags",
            passed=chk2_ok,
            details="All profiled resources declare official NRCeS StructureDefinition URLs."
            if chk2_ok
            else f"Missing profiles: {missing_profiles}",
        )
    )

    # Find Claim resource
    claim_res = next(
        (e.get("resource") for e in entries if (e.get("resource") or {}).get("resourceType") == "Claim"),
        {},
    )

    # CHK-03: Claim.use enum
    claim_use = claim_res.get("use", "")
    chk3_ok = claim_use in valid_claim_uses
    if not chk3_ok:
        errors.append(f"Invalid Claim.use '{claim_use}'; must be one of {sorted(valid_claim_uses)}.")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-03",
            name="Claim.use Enum Validation",
            passed=chk3_ok,
            details=f"Claim.use='{claim_use}' is valid." if chk3_ok else f"Invalid Claim.use='{claim_use}'.",
        )
    )

    # CHK-04: urn:uuid: internal links & zero dangling references
    refs: list[tuple[str, str]] = []
    timestamps: list[tuple[str, str]] = []
    _walk_references_and_timestamps(bundle, "Bundle", refs, timestamps)
    bad_refs = [
        f"{p}={r}"
        for p, r in refs
        if not r.startswith("urn:uuid:") or r not in full_urls
    ]
    chk4_ok = len(bad_refs) == 0 and len(refs) > 0
    if not chk4_ok:
        errors.append(f"Dangling or non-urn:uuid references found: {bad_refs}")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-04",
            name="urn:uuid Reference Integrity",
            passed=chk4_ok,
            details=f"All {len(refs)} internal references resolve to matching urn:uuid fullUrl entries."
            if chk4_ok
            else f"Unresolved references: {bad_refs}",
        )
    )

    # CHK-05: Strict +05:30 IST timestamps (zero UTC 'Z')
    bad_ts = [
        f"{p}={ts}"
        for p, ts in timestamps
        if ISO_UTC_Z_RE.match(ts) or not ISO_IST_RE.match(ts)
    ]
    chk5_ok = len(bad_ts) == 0 and len(timestamps) > 0
    if not chk5_ok:
        errors.append(f"Timestamps missing +05:30 IST offset: {bad_ts}")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-05",
            name="IST +05:30 Timestamp Enforcement",
            passed=chk5_ok,
            details=f"All {len(timestamps)} FHIR timestamps carry +05:30 IST offset."
            if chk5_ok
            else f"Non-IST timestamps: {bad_ts}",
        )
    )

    # CHK-06: Hospital HFR ID consistency
    claim_hfr = ""
    for ext in claim_res.get("extension") or []:
        if "sender-hfr-id" in ext.get("url", ""):
            claim_hfr = ext.get("valueString", "")
    provider_ref = (claim_res.get("provider") or {}).get("reference", "")
    provider_org = next((e.get("resource") for e in entries if e.get("fullUrl") == provider_ref), {})
    org_hfr = ""
    for ident in provider_org.get("identifier") or []:
        if "facility.ndhm.gov.in" in ident.get("system", ""):
            org_hfr = ident.get("value", "")
    chk6_ok = bool(expected_hfr_id) and claim_hfr == expected_hfr_id and org_hfr == expected_hfr_id
    if not chk6_ok:
        errors.append(f"HFR ID mismatch: sender={claim_hfr}, providerOrg={org_hfr}, expected={expected_hfr_id}.")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-06",
            name="Hospital HFR ID Consistency",
            passed=chk6_ok,
            details=f"Verified HFR ID '{expected_hfr_id}' consistent across Claim sender and provider Organization."
            if chk6_ok
            else f"HFR mismatch ({claim_hfr} vs {org_hfr}).",
        )
    )

    # CHK-07: 1-based sequence integrity
    seq_errors: list[str] = []
    valid_dx_seqs = {d.get("sequence") for d in (claim_res.get("diagnosis") or []) if isinstance(d.get("sequence"), int) and d.get("sequence") >= 1}
    valid_ct_seqs = {c.get("sequence") for c in (claim_res.get("careTeam") or []) if isinstance(c.get("sequence"), int) and c.get("sequence") >= 1}
    valid_si_seqs = {s.get("sequence") for s in (claim_res.get("supportingInfo") or []) if isinstance(s.get("sequence"), int) and s.get("sequence") >= 1}

    for item in claim_res.get("item") or []:
        if not isinstance(item.get("sequence"), int) or item["sequence"] < 1:
            seq_errors.append(f"Invalid item.sequence={item.get('sequence')}")
        for ds in item.get("diagnosisSequence") or []:
            if ds < 1 or ds not in valid_dx_seqs:
                seq_errors.append(f"item[{item.get('sequence')}].diagnosisSequence={ds} invalid")
        for cs in item.get("careTeamSequence") or []:
            if cs < 1 or cs not in valid_ct_seqs:
                seq_errors.append(f"item[{item.get('sequence')}].careTeamSequence={cs} invalid")
        for iseq in item.get("informationSequence") or []:
            if iseq < 1 or iseq not in valid_si_seqs:
                seq_errors.append(f"item[{item.get('sequence')}].informationSequence={iseq} invalid")

    chk7_ok = len(seq_errors) == 0
    if not chk7_ok:
        errors.append(f"Sequence integrity failures: {seq_errors}")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-07",
            name="1-Based Sequence Integrity",
            passed=chk7_ok,
            details="All Claim.item diagnosis/careTeam/information sequences are 1-based and resolve."
            if chk7_ok
            else "; ".join(seq_errors),
        )
    )

    # CHK-08: supportingInfo structured vs attachment separation
    si_errors: list[str] = []
    for si in claim_res.get("supportingInfo") or []:
        codings = (si.get("category") or {}).get("coding") or []
        code = codings[0].get("code", "") if codings else ""
        if "valueReference" in si and code not in attach_codes:
            si_errors.append(f"seq {si.get('sequence')} uses valueReference with non-attachment code '{code}'")
        if "valueString" in si and code not in struct_codes:
            si_errors.append(f"seq {si.get('sequence')} uses valueString with non-structured code '{code}'")
    chk8_ok = len(si_errors) == 0
    if not chk8_ok:
        errors.append(f"supportingInfo category errors: {si_errors}")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-08",
            name="supportingInfo Code Separation",
            passed=chk8_ok,
            details="Structured codes (DIA/HDS/CD/INF/INV) and attachment codes (POI/POA/DEF/ATT/MB) properly separated."
            if chk8_ok
            else "; ".join(si_errors),
        )
    )

    # CHK-09: Single-pass base64 & 2MB/20MB size caps on DocumentReference attachments
    b64_errors: list[str] = []
    total_attach_bytes = 0
    for e in entries:
        res = e.get("resource") or {}
        if res.get("resourceType") != "DocumentReference":
            continue
        for c in res.get("content") or []:
            att = c.get("attachment") or {}
            b64_data = att.get("data", "")
            if not b64_data:
                continue
            try:
                raw = base64.b64decode(b64_data.encode("ascii"), validate=True)
            except (binascii.Error, ValueError):
                b64_errors.append(f"{att.get('title')}: invalid base64")
                continue
            total_attach_bytes += len(raw)
            if len(raw) > settings.max_doc_bytes:
                b64_errors.append(f"{att.get('title')}: exceeds 2 MB")
            # Reject double-base64
            if raw.lstrip().startswith((b"JVBERi", b"iVBORw", b"/9j/", b"data:")):
                b64_errors.append(f"{att.get('title')}: double-base64 signature detected")

    if total_attach_bytes > settings.max_claim_bytes:
        b64_errors.append(f"Total attachment payload {total_attach_bytes} exceeds 20 MB cap")
    chk9_ok = len(b64_errors) == 0
    if not chk9_ok:
        errors.append(f"Attachment encoding/size violations: {b64_errors}")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-09",
            name="Single-Pass Base64 & Payload Caps",
            passed=chk9_ok,
            details=f"Verified single-pass base64 across attachments ({total_attach_bytes / 1024:.1f} KB <= 20 MB)."
            if chk9_ok
            else "; ".join(b64_errors),
        )
    )

    # CHK-10: Exact Decimal Claim.total == sum(Claim.item.net)
    item_sum = Decimal("0.00")
    for item in claim_res.get("item") or []:
        net_val = (item.get("net") or {}).get("value", 0)
        item_sum += Decimal(str(net_val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    claim_total_dec = Decimal(str((claim_res.get("total") or {}).get("value", 0))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    chk10_ok = abs(item_sum - claim_total_dec) <= Decimal("0.01")
    if not chk10_ok:
        errors.append(f"Claim.total ({claim_total_dec}) != sum(Claim.item.net) ({item_sum}).")
    checks.append(
        ValidatorCheckItem(
            check_id="CHK-10",
            name="FHIR Decimal Total Integrity",
            passed=chk10_ok,
            details=f"Claim.total Rs. {claim_total_dec} matches sum of {len(claim_res.get('item') or [])} items."
            if chk10_ok
            else f"Total mismatch: {claim_total_dec} != {item_sum}",
        )
    )

    arithmetic = compute_decimal_arithmetic(extraction, payer_rulebook)
    if arithmetic.has_arithmetic_mismatch:
        warnings.append(
            f"Itemized line sum (Rs. {arithmetic.computed_itemized_sum_inr}) differs from "
            f"stated bill total (Rs. {arithmetic.stated_bill_grand_total_inr}) by Rs. {arithmetic.bill_discrepancy_inr}."
        )

    return ValidatorReport(
        layer1_passed=len(errors) == 0,
        layer2_enabled=settings.enable_healthcare_api_layer2,
        layer2_status=(
            "ENABLED (Google Cloud Healthcare API)"
            if settings.enable_healthcare_api_layer2
            else "DISABLED (Layer-1 Pure Python Active, $0)"
        ),
        error_count=len(errors),
        warning_count=len(warnings),
        checks=checks,
        errors=errors,
        warnings=warnings,
        arithmetic=arithmetic,
    )
