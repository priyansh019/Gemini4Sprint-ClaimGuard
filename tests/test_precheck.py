"""Unit tests for the Deterministic Multimodal Pre-Check Engine (F2)."""

from __future__ import annotations

import base64
import hashlib

from app.services.precheck import run_precheck


def test_valid_formats_pass_single_base64(
    sample_png_bytes: bytes,
    sample_jpg_bytes: bytes,
    sample_webp_bytes: bytes,
    sample_pdf_bytes: bytes,
) -> None:
    cases = [
        ("note.png", "image/png", sample_png_bytes),
        ("note.jpg", "image/jpeg", sample_jpg_bytes),
        ("note.webp", "image/webp", sample_webp_bytes),
        ("bill.pdf", "application/pdf", sample_pdf_bytes),
    ]
    for fname, mime, raw in cases:
        res = run_precheck(fname, mime, raw)
        assert res.passed is True, f"{fname} failed: {res.errors}"
        assert res.mime_type == mime
        assert res.single_base64_verified is True


def test_corrupted_magic_bytes_rejected() -> None:
    res = run_precheck("fake.pdf", "application/pdf", b"NOT_A_REAL_PDF_OR_IMAGE_123456")
    assert res.passed is False
    assert any("magic bytes" in e.lower() for e in res.errors)


def test_empty_file_rejected() -> None:
    res = run_precheck("empty.png", "image/png", b"")
    assert res.passed is False
    assert any("empty" in e.lower() for e in res.errors)


def test_oversized_2mb_document_rejected(sample_png_bytes: bytes) -> None:
    oversized = sample_png_bytes + (b"\x00" * (2 * 1024 * 1024))
    res = run_precheck("huge.png", "image/png", oversized)
    assert res.passed is False
    assert any("2 mb" in e.lower() for e in res.errors)


def test_oversized_20mb_claim_total_rejected(sample_png_bytes: bytes) -> None:
    res = run_precheck(
        "extra.png",
        "image/png",
        sample_png_bytes,
        existing_claim_total_bytes=20 * 1024 * 1024,
    )
    assert res.passed is False
    assert any("20 mb" in e.lower() for e in res.errors)


def test_duplicate_sha256_rejected(sample_png_bytes: bytes) -> None:
    digest = hashlib.sha256(sample_png_bytes).hexdigest()
    res = run_precheck("dup.png", "image/png", sample_png_bytes, existing_sha256s=[digest])
    assert res.passed is False
    assert any("duplicate" in e.lower() for e in res.errors)


def test_double_base64_and_data_uri_rejected(sample_pdf_bytes: bytes, sample_png_bytes: bytes) -> None:
    b64_pdf = base64.b64encode(sample_pdf_bytes)
    res_b64 = run_precheck("double.pdf", "application/pdf", b64_pdf)
    assert res_b64.passed is False
    assert res_b64.single_base64_verified is False
    assert any("pre-base64" in e.lower() or "double-base64" in e.lower() for e in res_b64.errors)

    data_uri = b"data:image/png;base64," + base64.b64encode(sample_png_bytes)
    res_uri = run_precheck("uri.png", "image/png", data_uri)
    assert res_uri.passed is False
    assert res_uri.single_base64_verified is False
