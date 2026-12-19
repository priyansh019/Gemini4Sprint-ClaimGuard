"""IRDAI Master Circular (29 May 2024) SLA Clock Tracker (F11)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

IST = timezone(timedelta(hours=5, minutes=30))


def compute_sla_status(claim_meta: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Compute live IRDAI 1-hour pre-auth and 3-hour final discharge SLA state.

    Separates internal hospital intake time from insurer receipt time (all +05:30 IST).
    """
    ref_now = (now or datetime.now(IST)).astimezone(IST)
    claim_use = claim_meta.get("claim_use", "preauthorization")
    sla_minutes = int(claim_meta.get("sla_window_minutes") or (180 if claim_use == "claim" else 60))
    window_label = "3h Final Discharge SLA" if sla_minutes >= 180 else "1h Pre-Auth Decision SLA"

    intake_raw = claim_meta.get("hospital_intake_at")
    insurer_raw = claim_meta.get("insurer_received_at")

    try:
        intake_dt = datetime.fromisoformat(intake_raw).astimezone(IST) if intake_raw else ref_now
    except ValueError:
        intake_dt = ref_now

    hospital_elapsed_min = max(0, int((ref_now - intake_dt).total_seconds() // 60))

    if insurer_raw:
        try:
            insurer_dt = datetime.fromisoformat(insurer_raw).astimezone(IST)
            insurer_elapsed_min = max(0, int((ref_now - insurer_dt).total_seconds() // 60))
        except ValueError:
            insurer_elapsed_min = 0
            insurer_raw = ""
    else:
        insurer_elapsed_min = 0

    # Anchor countdown to insurer receipt if dispatched, else hospital readiness clock
    active_elapsed = insurer_elapsed_min if insurer_raw else hospital_elapsed_min
    remaining_min = max(0, sla_minutes - active_elapsed)
    buffer_pct = (remaining_min / sla_minutes) * 100.0 if sla_minutes > 0 else 0.0

    if remaining_min == 0 or active_elapsed > sla_minutes:
        badge_color = "red"
        badge_label = "BREACH RISK"
    elif buffer_pct < 25.0:
        badge_color = "amber"
        badge_label = "<25% BUFFER"
    else:
        badge_color = "green"
        badge_label = "ON TRACK"

    return {
        "window_minutes": sla_minutes,
        "window_label": window_label,
        "hospital_intake_at": intake_dt.isoformat(timespec="seconds"),
        "insurer_received_at": insurer_raw or "Not yet dispatched to Insurer",
        "hospital_elapsed_min": hospital_elapsed_min,
        "insurer_elapsed_min": insurer_elapsed_min,
        "remaining_minutes": remaining_min,
        "buffer_pct": round(buffer_pct, 1),
        "badge_color": badge_color,
        "badge_label": badge_label,
        "circular_ref": "IRDAI Master Circular (29 May 2024)",
    }
