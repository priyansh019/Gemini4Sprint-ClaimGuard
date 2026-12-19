"""Live unauthenticated verification script for deployed ClaimGuard NHCX Cloud Run URL."""

from __future__ import annotations

import json
import sys

import httpx


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python scripts/verify_live_cloudrun.py <CLOUD_RUN_URL>")
        return 2
    base_url = sys.argv[1].rstrip("/")

    with httpx.Client(base_url=base_url, timeout=120.0, follow_redirects=False) as client:
        # 1. Liveness & Readiness (/health and /livez are forwarded externally by GFE; /healthz is GFE-reserved)
        h = client.get("/health")
        assert h.status_code == 200, f"/health failed: {h.status_code} {h.text}"
        print("HEALTH :", h.json())

        r = client.get("/readyz")
        assert r.status_code == 200, f"/readyz failed: {r.status_code} {r.text}"
        rj = r.json()
        assert rj["checks"]["firestore"].startswith("ok"), rj
        assert rj["checks"]["gcs"] == "ok", rj
        assert rj["checks"]["layer2_healthcare_api"] == "disabled", rj
        print("READYZ :", rj)

        # 2. Public UI & Sandbox Banner
        dash = client.get("/")
        assert dash.status_code == 200, f"/ failed: {dash.status_code}"
        assert "SANDBOX / SIMULATION ONLY" in dash.text
        detail = client.get("/claims/CG-DEMO-001")
        assert detail.status_code == 200
        print("UI ROUTES (/ and /claims/CG-DEMO-001): 200 OK")

        # 3. Reset Case 1, run live Gemini 3.8 Flash audit
        ld = client.post("/api/demo/load/case1_icu_sepsis")
        assert ld.status_code == 200, ld.text
        a1 = client.post("/api/claims/CG-DEMO-001/audit?force_live=true")
        assert a1.status_code == 200, a1.text
        run1 = a1.json()["run"]
        tpa1 = run1["tpa_verdicts"]
        print(
            f"LIVE CASE 1 (Pre-Addendum): score={tpa1['readiness_score']}, "
            f"blocking={tpa1['blocking_query_count']}, "
            f"layer1={run1['validator_report']['layer1_passed']}, "
            f"cost=${run1['telemetry']['estimated_usd']}, ms={run1['telemetry']['total_latency_ms']}"
        )
        assert tpa1["readiness_score"] == 36
        assert tpa1["blocking_query_count"] == 3
        assert run1["validator_report"]["layer1_passed"] is True

        # 4. 1-Tap Duty Doctor Addendum Re-Audit
        add_payload = {
            "practitioner_name": "Dr. Kavita Deshmukh (Synthetic Duty Doctor)",
            "practitioner_id": "NMC-SYN-88412",
            "items": [
                {
                    "rule_id": "SYN-ICU-01",
                    "decision": "confirm",
                    "spo2_value": "87% on room air",
                    "sofa_or_gcs_value": "SOFA 7; O2 6L/min",
                },
                {
                    "rule_id": "SYN-ABX-01",
                    "decision": "confirm",
                    "culture_or_empiric_rationale": "Empiric urosepsis carbapenem protocol; blood culture pending.",
                },
                {
                    "rule_id": "SYN-DOC-01",
                    "decision": "confirm",
                    "clinician_note": "Culture requisition verified.",
                },
            ],
        }
        a2 = client.post("/api/claims/CG-DEMO-001/addendum", json=add_payload)
        assert a2.status_code == 200, a2.text
        run2 = a2.json()["run"]
        tpa2 = run2["tpa_verdicts"]
        print(
            f"LIVE CASE 1 (Post-Addendum): score={tpa2['readiness_score']}, "
            f"blocking={tpa2['blocking_query_count']}, "
            f"diff={run2['diff_summary']['summary_text']}"
        )
        assert tpa2["readiness_score"] == 100
        assert tpa2["blocking_query_count"] == 0

        # 5. Download & verify NHCX FHIR R4 ClaimBundle JSON
        b_resp = client.get("/api/claims/CG-DEMO-001/export/bundle.json")
        assert b_resp.status_code == 200, b_resp.text
        bundle = json.loads(b_resp.text)
        assert bundle["resourceType"] == "Bundle"
        assert bundle["type"] == "collection"
        assert "+05:30" in bundle["timestamp"]
        print(f"FHIR R4 EXPORT: Bundle.type={bundle['type']}, entries={len(bundle['entry'])}, ts={bundle['timestamp']}")

        # 6. Reset CG-DEMO-001 cleanly & verify all 4 demo cases are present for live judging
        reset_resp = client.post("/api/demo/load/case1_icu_sepsis")
        assert reset_resp.status_code == 200
        claims = client.get("/api/claims").json()["claims"]
        ids = sorted(c["claim_id"] for c in claims if c["claim_id"].startswith("CG-DEMO-"))
        print("PRISTINE DEMO QUEUE:", ids)
        assert ids == ["CG-DEMO-001", "CG-DEMO-002", "CG-DEMO-003", "CG-DEMO-004"]

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
