"""Export Kit Generator: FHIR Bundle JSON, Printable Audit Report (HTML/MD), Deduction Summary (F12)."""

from __future__ import annotations

import html
import json
from typing import Any


def build_deduction_summary_json(claim: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    tpa = run.get("tpa_verdicts") or {}
    val = run.get("validator_report") or {}
    arith = val.get("arithmetic") or {}
    return {
        "sandbox_notice": "SANDBOX / SIMULATION ONLY — Synthetic data & mock TPA rules.",
        "claim_id": claim.get("claim_id"),
        "claim_number": claim.get("claim_number"),
        "payer_id": claim.get("payer_id"),
        "run_id": run.get("run_id"),
        "readiness_score": tpa.get("readiness_score", 0),
        "blocking_query_count": tpa.get("blocking_query_count", 0),
        "computed_itemized_sum_inr": arith.get("computed_itemized_sum_inr", "0.00"),
        "stated_bill_grand_total_inr": arith.get("stated_bill_grand_total_inr", "0.00"),
        "bill_discrepancy_inr": arith.get("bill_discrepancy_inr", "0.00"),
        "non_payable_total_inr": arith.get("non_payable_total_inr", "0.00"),
        "non_payable_items": arith.get("non_payable_items", []),
        "duplicate_lines": arith.get("duplicate_lines", []),
        "room_rent_per_day_inr": arith.get("room_rent_per_day_inr", "0.00"),
        "room_rent_cap_inr": arith.get("room_rent_cap_inr", "0.00"),
        "total_deduction_risk_inr": tpa.get("total_deduction_risk_inr", "0.00"),
        "rule_deductions": [
            {
                "rule_id": v["rule_id"],
                "verdict": v["verdict"],
                "severity": v["severity"],
                "estimated_deduction_inr": v["estimated_deduction_inr"],
                "clause_citation": v["clause_citation"],
                "finding": v["finding"],
            }
            for v in tpa.get("verdicts", [])
            if v.get("verdict") != "PASS"
        ],
    }


def render_audit_report_markdown(claim: dict[str, Any], run: dict[str, Any]) -> str:
    tpa = run.get("tpa_verdicts") or {}
    val = run.get("validator_report") or {}
    arith = val.get("arithmetic") or {}
    lines = [
        "# ClaimGuard NHCX — Pre-Submission Cashless Audit Report",
        "",
        "> **SANDBOX / SIMULATION ONLY:** Synthetic data & mock TPA rules. Clinical documentation assistant only; does not diagnose or transmit to live ABDM/NHCX servers.",
        "",
        f"- **Claim ID:** `{claim.get('claim_id')}` (`{claim.get('claim_number')}`)",
        f"- **Status:** {claim.get('status')}",
        f"- **Payer:** {claim.get('payer_name', claim.get('payer_id'))}",
        f"- **Readiness Score:** **{tpa.get('readiness_score', 0)} / 100**",
        f"- **Blocking Queries:** {tpa.get('blocking_query_count', 0)}",
        f"- **Estimated Deduction Risk:** Rs. {tpa.get('total_deduction_risk_inr', '0.00')}",
        f"- **Layer-1 FHIR R4 Validator:** {'PASS' if val.get('layer1_passed') else 'FAIL'} ({val.get('error_count', 0)} errors)",
        f"- **Decimal Itemized Total vs. Stated Total:** Rs. {arith.get('computed_itemized_sum_inr', '0.00')} vs. Rs. {arith.get('stated_bill_grand_total_inr', '0.00')}",
        "",
        "## Policy Rule Verdicts",
        "| Rule | Verdict | Severity | Est. Deduction (INR) | Finding |",
        "| :--- | :--- | :--- | ---: | :--- |",
    ]
    for v in tpa.get("verdicts", []):
        lines.append(
            f"| `{v['rule_id']}` | **{v['verdict']}** | {v['severity']} | {v['estimated_deduction_inr']} | {v['finding']} |"
        )
    return "\n".join(lines)


def render_audit_report_html(claim: dict[str, Any], run: dict[str, Any]) -> str:
    tpa = run.get("tpa_verdicts") or {}
    val = run.get("validator_report") or {}
    arith = val.get("arithmetic") or {}
    rows = []
    for v in tpa.get("verdicts", []):
        color = "#059669" if v["verdict"] == "PASS" else ("#DC2626" if v["severity"] == "BLOCKING_QUERY" else "#D97706")
        rows.append(
            f"<tr>"
            f"<td><code>{html.escape(v['rule_id'])}</code></td>"
            f"<td style='color:{color};font-weight:700'>{html.escape(v['verdict'])}</td>"
            f"<td>{html.escape(v['severity'])}</td>"
            f"<td style='text-align:right'>Rs. {html.escape(str(v['estimated_deduction_inr']))}</td>"
            f"<td>{html.escape(v['finding'])}<br><small style='color:#4B5563'>{html.escape(v['clause_citation'])}</small></td>"
            f"</tr>"
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>ClaimGuard NHCX Audit Report — {html.escape(str(claim.get('claim_number')))}</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; margin: 2rem; color: #111827; }}
  .banner {{ background: #FEF3C7; border: 1px solid #F59E0B; padding: 0.75rem 1rem; border-radius: 6px; margin-bottom: 1.5rem; font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 1rem; }}
  th, td {{ border: 1px solid #E5E7EB; padding: 0.6rem; text-align: left; vertical-align: top; }}
  th {{ background: #F9FAFB; }}
  .kpi {{ display: inline-block; margin-right: 1.5rem; padding: 0.5rem 1rem; border: 1px solid #E5E7EB; border-radius: 6px; }}
</style>
</head>
<body>
  <div class="banner">SANDBOX / SIMULATION ONLY — Synthetic data & mock TPA rules. Clinical documentation assistant only; does not diagnose or transmit to live ABDM/NHCX servers.</div>
  <h1>ClaimGuard NHCX — Pre-Submission Cashless Audit Report</h1>
  <p><strong>Claim:</strong> {html.escape(str(claim.get('claim_number')))} ({html.escape(str(claim.get('claim_id')))}) |
     <strong>Status:</strong> {html.escape(str(claim.get('status')))} |
     <strong>Payer:</strong> {html.escape(str(claim.get('payer_name', claim.get('payer_id'))))}</p>
  <div>
    <div class="kpi">Readiness Score: <strong>{tpa.get('readiness_score', 0)}/100</strong></div>
    <div class="kpi">Blocking Queries: <strong>{tpa.get('blocking_query_count', 0)}</strong></div>
    <div class="kpi">Deduction Risk: <strong>Rs. {html.escape(str(tpa.get('total_deduction_risk_inr', '0.00')))}</strong></div>
    <div class="kpi">Itemized Sum: <strong>Rs. {html.escape(str(arith.get('computed_itemized_sum_inr', '0.00')))}</strong></div>
  </div>
  <h2>Policy Rule Evaluation</h2>
  <table>
    <thead><tr><th>Rule</th><th>Verdict</th><th>Severity</th><th>Est. Deduction</th><th>Finding & Clause</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</body>
</html>"""
