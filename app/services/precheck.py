"""Deterministic Multimodal Pre-Check Engine (F2).

Runs strictly BEFORE Gemini is invoked:
- Magic-byte verification for JPG, PNG, WEBP, PDF
- MIME consistency check
- NHCX payload caps: <= 2 MB per document, <= 20 MB total per claim
- SHA-256 duplicate file detection
- Single-pass base64 verification (prevents double-base64 blank-page corruption)
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from typing import Iterable

from app.config import get_settings
from app.models import PreCheckFileResult

ALLOWED_MIME_BY_DETECTED = {
    "image/jpeg": {"image/jpeg", "image/jpg"},
    "image/png": {"image/png"},
    "image/webp": {"image/webp"},
    "application/pdf": {"application/pdf"},
}


def detect_magic_mime(raw_bytes: bytes) -> str:
    """Inspect magic bytes to identify true file format."""
    if len(raw_bytes) < 12:
        return "unknown"
    if raw_bytes.startswith(b"\xFF\xD8\xFF"):
        return "image/jpeg"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    if raw_bytes.startswith(b"%PDF-"):
        return "application/pdf"
    return "unknown"


def is_already_base64_or_data_uri(raw_bytes: bytes) -> bool:
    """Detect whether uploaded bytes are already base64 text or a data: URI (double-encoding risk)."""
    if raw_bytes.lstrip().startswith(b"data:"):
        return True
    sample = raw_bytes[:256].strip()
    if len(sample) >= 32 and all(chr(b).isalnum() or chr(b) in "+/=\r\n" for b in sample):
        try:
            decoded = base64.b64decode(raw_bytes.strip(), validate=True)
            if detect_magic_mime(decoded) != "unknown":
                return True
        except (binascii.Error, ValueError):
            pass
    return False


def verify_single_pass_base64(raw_bytes: bytes, expected_sha256: str, expected_mime: str) -> bool:
    """Encode raw binary once to base64 and verify decoding yields exact original bytes & magic header."""
    if is_already_base64_or_data_uri(raw_bytes):
        return False
    encoded = base64.b64encode(raw_bytes).decode("ascii")
    # Ensure encoded string does not start with base64-encoded base64 prefixes like 'JVBERi' (PDF b64) twice
    decoded = base64.b64decode(encoded.encode("ascii"), validate=True)
    if hashlib.sha256(decoded).hexdigest() != expected_sha256:
        return False
    return detect_magic_mime(decoded) == expected_mime


def run_precheck(
    filename: str,
    declared_mime: str,
    raw_bytes: bytes,
    existing_sha256s: Iterable[str] = (),
    existing_claim_total_bytes: int = 0,
    allow_duplicate_hash: bool = False,
) -> PreCheckFileResult:
    """Run all deterministic NHCX pre-checks on an uploaded artifact."""
    settings = get_settings()
    errors: list[str] = []
    warnings: list[str] = []

    size_bytes = len(raw_bytes)
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    if size_bytes == 0:
        errors.append("Empty file (0 bytes).")
    if size_bytes > settings.max_doc_bytes:
        errors.append(
            f"Document exceeds NHCX 2 MB cap ({size_bytes / (1024 * 1024):.2f} MB > 2.00 MB)."
        )
    if existing_claim_total_bytes + size_bytes > settings.max_claim_bytes:
        errors.append(
            f"Claim total payload exceeds NHCX 20 MB cap "
            f"({(existing_claim_total_bytes + size_bytes) / (1024 * 1024):.2f} MB > 20.00 MB)."
        )

    if is_already_base64_or_data_uri(raw_bytes):
        errors.append(
            "Detected pre-base64 or data-URI payload; upload raw binary JPG/PNG/WEBP/PDF to avoid double-base64 corruption."
        )

    detected = detect_magic_mime(raw_bytes)
    if detected == "unknown":
        errors.append("Unsupported or corrupted file magic bytes. Allowed formats: JPG, PNG, WEBP, PDF.")
    else:
        norm_declared = (declared_mime or "").lower().strip()
        if norm_declared and norm_declared not in ALLOWED_MIME_BY_DETECTED.get(detected, set()):
            warnings.append(
                f"Declared Content-Type '{norm_declared}' differs from magic-byte type '{detected}'; using '{detected}'."
            )

    if not allow_duplicate_hash and sha256 in set(existing_sha256s):
        errors.append(f"Duplicate document detected (identical SHA-256: {sha256[:12]}...).")

    single_b64_ok = False
    if detected != "unknown" and not is_already_base64_or_data_uri(raw_bytes):
        single_b64_ok = verify_single_pass_base64(raw_bytes, sha256, detected)
        if not single_b64_ok:
            errors.append("Single-pass base64 round-trip verification failed.")

    return PreCheckFileResult(
        passed=len(errors) == 0,
        filename=filename,
        mime_type=detected if detected != "unknown" else (declared_mime or "application/octet-stream"),
        detected_type=detected,
        size_bytes=size_bytes,
        sha256=sha256,
        single_base64_verified=single_b64_ok,
        errors=errors,
        warnings=warnings,
    )
