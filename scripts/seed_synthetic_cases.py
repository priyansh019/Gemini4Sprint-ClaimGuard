"""Seed live Firestore (default) and GCS bucket with synthetic demo cases 1-4 & reference tables."""

from __future__ import annotations

import sys
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
load_dotenv(REPO_ROOT / ".env")

from app.services.demo_loader import seed_all_synthetic_cases
from app.services.storage import get_repository


def main() -> None:
    repo = get_repository()
    seeded = seed_all_synthetic_cases(repo)
    print(f"Seeded {len(seeded)} synthetic demo cases into Firestore + GCS:")
    for claim in seeded:
        docs = repo.list_documents(claim["claim_id"])
        print(
            f"  - {claim['claim_id']} ({claim['claim_number']}): "
            f"{len(docs)} docs | payer={claim['payer_id']} | use={claim['claim_use']}"
        )
        for d in docs:
            print(f"      * [{d['slot']}] {d['filename']} ({d['size_bytes']} B) -> {d['gcs_uri']}")


if __name__ == "__main__":
    main()
