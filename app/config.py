"""Application configuration, pinned models, and USD telemetry pricing helpers."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Google Cloud & Gemini Platform
    google_cloud_project: str = "geminisprint26del-4661"
    google_cloud_location: str = "global"
    google_cloud_fast_location: str = "asia-south1"
    google_genai_use_enterprise: bool = True

    # Pinned active models verified in Phase 2
    gemini_model_primary: str = "gemini-3.8-flash"
    gemini_model_fast: str = "gemini-3.5-flash-lite"
    gemini_api_key: str = ""

    # Storage & Database
    region: str = "asia-south1"
    gcs_bucket: str = "claimguard-nhcx-geminisprint26del-4661"
    firestore_database: str = "(default)"
    use_inmemory_store: bool = False

    # Validation & Budget Guardrails
    enable_healthcare_api_layer2: bool = False
    monthly_budget_cap_usd: Decimal = Decimal("5.00")
    cached_demo_replay_default: bool = False
    session_secret: str = "dev-local-ephemeral-secret-change-in-prod"
    rate_limit_max_audits_per_hour: int = 40

    # Synthetic Hospital Identity (ABDM HFR Sandbox ID)
    hospital_hfr_id: str = "IN07100004661"
    hospital_name: str = "Sankalp Multi-Specialty Hospital (Synthetic Sandbox)"
    hospital_rohini_id: str = "8900080466100"

    # NHCX Caps
    max_doc_bytes: int = 2 * 1024 * 1024
    max_claim_bytes: int = 20 * 1024 * 1024


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
TEMPLATES_DIR = BASE_DIR / "templates"


# Conservative per-1M token pricing (USD) for live budget guardrail estimation
MODEL_PRICING_PER_1M: dict[str, dict[str, Decimal]] = {
    "gemini-3.8-flash": {
        "input": Decimal("0.30"),
        "output": Decimal("2.50"),
        "thinking": Decimal("2.50"),
    },
    "gemini-3.5-flash-lite": {
        "input": Decimal("0.10"),
        "output": Decimal("0.40"),
        "thinking": Decimal("0.40"),
    },
    "gemini-4-hydrogen": {
        "input": Decimal("0.35"),
        "output": Decimal("2.75"),
        "thinking": Decimal("2.75"),
    },
}


def estimate_token_cost_usd(
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    thinking_tokens: int = 0,
) -> Decimal:
    """Compute conservative USD spend estimate using Decimal arithmetic."""
    rates = MODEL_PRICING_PER_1M.get(
        model_id,
        {"input": Decimal("0.30"), "output": Decimal("2.50"), "thinking": Decimal("2.50")},
    )
    million = Decimal("1000000")
    cost = (
        (Decimal(max(0, input_tokens)) * rates["input"])
        + (Decimal(max(0, output_tokens)) * rates["output"])
        + (Decimal(max(0, thinking_tokens)) * rates["thinking"])
    ) / million
    return cost.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


RoleType = Literal["billing_desk", "duty_doctor", "admin_auditor"]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
