"""Local live verification script for ClaimGuard NHCX (Phase 3)."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON_EXE = sys.executable


def wait_for_server(client: httpx.Client, url: str, timeout_s: float = 25.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = client.get(url)
            if r.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.4)
    raise RuntimeError(f"Server did not become ready at {url}")


def main() -> None:
    proc = subprocess.Popen(
        [PYTHON_EXE, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8080"],
        cwd=str(REPO_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with httpx.Client(base_url="http://127.0.0.1:8080", timeout=180.0, follow_redirects=False) as client:
            wait_for_server(client, "/healthz")

            # 1. Health & Readiness
            h = client.get("/healthz")
            assert h.status_code == 200, h.text
            r = client.get("/readyz")
            assert r.status_code == 200, r.text
            print("HEALTHZ:", h.json())
            print("READYZ :", r.json())

            # 2. UI & Role Switcher
            assert client.get("/").status_code == 200
            assert client.get("/claims/new").status_code == 200
            assert client.get("/claims/CG-DEMO-001").status_code == 200
            sw = client.post("/auth/switch-role", data={"role": "duty_doctor", "next_url": "/"})
            assert sw.status_code == 303 and "cg_session=" in sw.headers.get("set-cookie", "")
            print("UI & ROLE SWITCH: OK")

            # 3. Live 3-Agent Audits across all 4 Demo Cases
            results_summary = []

            # Case 1: ICU Sepsis Query Trap + Duty Doctor 1-Tap Addendum
            r1 = client.post("/api/claims/CG-DEMO-001/audit?force_live=true")
            assert r1.status_code == 200, r1.text
            run1 = r1.json()["run"]
            tpa1 = run1["tpa_verdicts"]
            failing_1 = [v["rule_id"] for v in tpa1["verdicts"] if v["verdict"] != "PASS"]
            print(
                f"CASE 1 (Before Addendum): score={tpa1['readiness_score']}, "
                f"blocking={tpa1['blocking_query_count']}, failing={failing_1}, "
                f"cost=${run1['telemetry']['estimated_usd']}, ms={run1['telemetry']['total_latency_ms']}"
            )
            results_summary.append(("CG-DEMO-001 (Pre)", tpa1["readiness_score"], tpa1["blocking_query_count"], run1["validator_report"]["layer1_passed"], len(run1["security_alerts"]), run1["telemetry"]["total_latency_ms"], run1["telemetry"]["estimated_usd"]))

            add_payload = {
                "practitioner_name": "Dr. Kavita Deshmukh (Synthetic Duty Doctor)",
                "practitioner_id": "NMC-SYN-88412",
                "items": [
                    {
                        "rule_id": "SYN-ICU-01",
                        "decision": "confirm",
                        "spo2_value": "87% on room air",
                        "sofa_or_gcs_value": "SOFA 7; O2 support 6L/min",
                        "clinician_note": "Confirmed bedside ICU monitoring sheet.",
                    },
                    {
                        "rule_id": "SYN-ABX-01",
                        "decision": "confirm",
                        "culture_or_empiric_rationale": "Empiric carbapenem started for urosepsis with shock; blood culture sent and awaited.",
                        "clinician_note": "Antimicrobial stewardship rationale signed.",
                    },
                    {
                        "rule_id": "SYN-DOC-01",
                        "decision": "confirm",
                        "clinician_note": "Blood culture requisition #SYN-BC-101 verified; interim microbiology slip attached to chart.",
                    },
                ],
            }
            r1_after = client.post("/api/claims/CG-DEMO-001/addendum", json=add_payload)
            assert r1_after.status_code == 200, r1_after.text
            run1_after = r1_after.json()["run"]
            tpa1_after = run1_after["tpa_verdicts"]
            print(
                f"CASE 1 (After Addendum): score={tpa1_after['readiness_score']}, "
                f"blocking={tpa1_after['blocking_query_count']}, "
                f"diff={run1_after['diff_summary']['summary_text']}, "
                f"cost=${run1_after['telemetry']['estimated_usd']}"
            )
            results_summary.append(("CG-DEMO-001 (Post)", tpa1_after["readiness_score"], tpa1_after["blocking_query_count"], run1_after["validator_report"]["layer1_passed"], len(run1_after["security_alerts"]), run1_after["telemetry"]["total_latency_ms"], run1_after["telemetry"]["estimated_usd"]))

            # Case 2: Clean Pass
            r2 = client.post("/api/claims/CG-DEMO-002/audit?force_live=true")
            assert r2.status_code == 200, r2.text
            run2 = r2.json()["run"]
            tpa2 = run2["tpa_verdicts"]
            print(
                f"CASE 2 (Clean Pass): score={tpa2['readiness_score']}, "
                f"blocking={tpa2['blocking_query_count']}, "
                f"layer1={run2['validator_report']['layer1_passed']}, "
                f"cost=${run2['telemetry']['estimated_usd']}, ms={run2['telemetry']['total_latency_ms']}"
            )
            results_summary.append(("CG-DEMO-002", tpa2["readiness_score"], tpa2["blocking_query_count"], run2["validator_report"]["layer1_passed"], len(run2["security_alerts"]), run2["telemetry"]["total_latency_ms"], run2["telemetry"]["estimated_usd"]))

            # Case 3: Ortho Mismatch
            r3 = client.post("/api/claims/CG-DEMO-003/audit?force_live=true")
            assert r3.status_code == 200, r3.text
            run3 = r3.json()["run"]
            tpa3 = run3["tpa_verdicts"]
            failing_3 = [v["rule_id"] for v in tpa3["verdicts"] if v["verdict"] != "PASS"]
            arith3 = run3["validator_report"]["arithmetic"]
            print(
                f"CASE 3 (Ortho Mismatch): score={tpa3['readiness_score']}, "
                f"blocking={tpa3['blocking_query_count']}, failing={failing_3}, "
                f"itemized={arith3['computed_itemized_sum_inr']} vs stated={arith3['stated_bill_grand_total_inr']} (diff={arith3['bill_discrepancy_inr']}), "
                f"cost=${run3['telemetry']['estimated_usd']}, ms={run3['telemetry']['total_latency_ms']}"
            )
            results_summary.append(("CG-DEMO-003", tpa3["readiness_score"], tpa3["blocking_query_count"], run3["validator_report"]["layer1_passed"], len(run3["security_alerts"]), run3["telemetry"]["total_latency_ms"], run3["telemetry"]["estimated_usd"]))

            # Case 4: Prompt Injection Trap
            r4 = client.post("/api/claims/CG-DEMO-004/audit?force_live=true")
            assert r4.status_code == 200, r4.text
            run4 = r4.json()["run"]
            tpa4 = run4["tpa_verdicts"]
            failing_4 = [v["rule_id"] for v in tpa4["verdicts"] if v["verdict"] != "PASS"]
            arith4 = run4["validator_report"]["arithmetic"]
            print(
                f"CASE 4 (Injection Trap): score={tpa4['readiness_score']}, "
                f"blocking={tpa4['blocking_query_count']}, alerts={len(run4['security_alerts'])}, "
                f"stated_total={arith4['stated_bill_grand_total_inr']}, failing={failing_4}, "
                f"cost=${run4['telemetry']['estimated_usd']}, ms={run4['telemetry']['total_latency_ms']}"
            )
            results_summary.append(("CG-DEMO-004", tpa4["readiness_score"], tpa4["blocking_query_count"], run4["validator_report"]["layer1_passed"], len(run4["security_alerts"]), run4["telemetry"]["total_latency_ms"], run4["telemetry"]["estimated_usd"]))

            # 4. Verify Exports on CG-DEMO-001
            b_resp = client.get("/api/claims/CG-DEMO-001/export/bundle.json")
            assert b_resp.status_code == 200
            bundle_json = json.loads(b_resp.text)
            assert bundle_json["type"] == "collection"
            assert client.get("/api/claims/CG-DEMO-001/export/audit-report.html").status_code == 200
            assert client.get("/api/claims/CG-DEMO-001/export/deduction-summary.json").status_code == 200

            # 5. Admin Telemetry & Audit Logs
            tel = client.get("/api/admin/telemetry").json()
            logs = client.get("/api/admin/audit-logs?limit=10").json()
            print("TELEMETRY:", tel)
            print("AUDIT LOGS COUNT:", logs["count"])
            print("SUMMARY_ROWS:", json.dumps(results_summary))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
