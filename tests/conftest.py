"""Shared pytest fixtures using isolated InMemoryRepository (zero live GCP calls)."""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from reportlab.lib.pagesizes import A4
from reportlab.platypus import Paragraph, SimpleDocTemplate
from reportlab.lib.styles import getSampleStyleSheet

# Force isolated in-memory storage BEFORE importing app modules
os.environ["USE_INMEMORY_STORE"] = "true"
os.environ["SESSION_SECRET"] = "pytest-ephemeral-secret"

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import get_settings
from app.main import app
from app.services import storage as storage_mod
from app.services.fhir_builder import load_reference_codes
from app.services.rules_engine import load_payer_rulebooks


@pytest.fixture(autouse=True)
def isolated_repo(monkeypatch: pytest.MonkeyPatch) -> storage_mod.InMemoryRepository:
    monkeypatch.setenv("USE_INMEMORY_STORE", "true")
    get_settings.cache_clear()
    repo = storage_mod.InMemoryRepository()
    repo.seed_reference_data(load_payer_rulebooks(), load_reference_codes())
    storage_mod._repo_singleton = repo
    return repo


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture()
def sample_png_bytes() -> bytes:
    img = Image.new("RGB", (320, 120), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((12, 20), "Synthetic Case Sheet PNG", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def sample_jpg_bytes() -> bytes:
    img = Image.new("RGB", (320, 120), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((12, 20), "Synthetic Case Sheet JPG", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture()
def sample_webp_bytes() -> bytes:
    img = Image.new("RGB", (320, 120), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((12, 20), "Synthetic Case Sheet WEBP", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="WEBP")
    return buf.getvalue()


@pytest.fixture()
def sample_pdf_bytes() -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4)
    styles = getSampleStyleSheet()
    doc.build([Paragraph("Synthetic Lab Report PDF", styles["Normal"])])
    return buf.getvalue()
