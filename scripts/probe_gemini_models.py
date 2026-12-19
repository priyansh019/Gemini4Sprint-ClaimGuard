"""Live probe for active Gemini models on Vertex AI / Gemini Enterprise Agent Platform.

Tests candidate models across asia-south1 and global for:
1. 1-token text smoke availability
2. Multimodal image input (in-memory PNG via Pillow)
3. Strict Pydantic v2 structured JSON output
4. ThinkingConfig(include_thoughts=True) thought summaries & token usage metadata
"""

from __future__ import annotations

import inspect
import io
import os
import time
from dataclasses import dataclass

from google import genai
from google.genai import types
from PIL import Image, ImageDraw
from pydantic import BaseModel

PROJECT_ID = os.getenv("GOOGLE_CLOUD_PROJECT", "geminisprint26del-4661")
CANDIDATE_MODELS = [
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
]
CANDIDATE_LOCATIONS = ["asia-south1", "global"]


class ProbeOutput(BaseModel):
    spo2_percent: int
    bill_amount_inr: int
    status: str


@dataclass
class ProbeResult:
    model: str
    location: str
    smoke_ok: bool
    multimodal_structured_ok: bool
    thought_summary_ok: bool
    latency_ms: int
    prompt_tokens: int
    output_tokens: int
    thought_tokens: int
    notes: str


def make_synthetic_probe_png() -> bytes:
    """Render an in-memory PNG containing synthetic clinical & billing text."""
    img = Image.new("RGB", (420, 120), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([(4, 4), (415, 115)], outline=(30, 64, 175), width=2)
    draw.text((16, 20), "Patient: Synthetic Test", fill=(17, 24, 39))
    draw.text((16, 50), "SpO2: 88% | Bill: Rs 12000", fill=(185, 28, 28))
    draw.text((16, 80), "Status: QUERY_RISK", fill=(17, 24, 39))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_client(project: str, location: str) -> genai.Client:
    """Instantiate google-genai Client targeting Enterprise/Vertex AI backend."""
    sig = inspect.signature(genai.Client.__init__)
    if "enterprise" in sig.parameters:
        return genai.Client(enterprise=True, project=project, location=location)
    return genai.Client(vertexai=True, project=project, location=location)


def probe_one(model: str, location: str, png_bytes: bytes) -> ProbeResult:
    client = build_client(PROJECT_ID, location)
    t0 = time.perf_counter()

    # 1. Text smoke test
    try:
        smoke = client.models.generate_content(
            model=model,
            contents="Reply with OK",
            config=types.GenerateContentConfig(max_output_tokens=16),
        )
        _ = smoke.text
    except Exception as exc:
        elapsed = int((time.perf_counter() - t0) * 1000)
        msg = str(exc).replace("\n", " ")
        return ProbeResult(
            model=model,
            location=location,
            smoke_ok=False,
            multimodal_structured_ok=False,
            thought_summary_ok=False,
            latency_ms=elapsed,
            prompt_tokens=0,
            output_tokens=0,
            thought_tokens=0,
            notes=f"Smoke failed: {msg[:140]}",
        )

    # 2. Combined multimodal + Pydantic structured JSON + thinking probe
    image_part = types.Part.from_bytes(data=png_bytes, mime_type="image/png")
    prompt = (
        "Read the synthetic clinical image and extract spo2_percent (int), "
        "bill_amount_inr (int), and status (str)."
    )

    t1 = time.perf_counter()
    thinking_configs = [
        types.ThinkingConfig(
            thinking_level=types.ThinkingLevel.LOW,
            include_thoughts=True,
        ),
        types.ThinkingConfig(include_thoughts=True),
        None,
    ]

    last_err = ""
    for tc in thinking_configs:
        try:
            cfg = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ProbeOutput,
                temperature=0.0,
                **({"thinking_config": tc} if tc is not None else {}),
            )
            resp = client.models.generate_content(
                model=model,
                contents=[prompt, image_part],
                config=cfg,
            )
            elapsed = int((time.perf_counter() - t1) * 1000)
            parsed = resp.parsed
            structured_ok = (
                isinstance(parsed, ProbeOutput)
                and parsed.spo2_percent == 88
                and parsed.bill_amount_inr == 12000
            )
            thoughts = []
            if resp.candidates and resp.candidates[0].content:
                for part in resp.candidates[0].content.parts or []:
                    if getattr(part, "thought", False) and getattr(part, "text", None):
                        thoughts.append(part.text)

            usage = getattr(resp, "usage_metadata", None)
            p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
            o_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
            t_tok = int(getattr(usage, "thoughts_token_count", 0) or 0)

            tc_note = (
                "LOW+thoughts"
                if tc and getattr(tc, "thinking_level", None)
                else ("include_thoughts" if tc else "no_thinking_cfg")
            )
            return ProbeResult(
                model=model,
                location=location,
                smoke_ok=True,
                multimodal_structured_ok=structured_ok,
                thought_summary_ok=bool(thoughts),
                latency_ms=elapsed,
                prompt_tokens=p_tok,
                output_tokens=o_tok,
                thought_tokens=t_tok,
                notes=f"OK ({tc_note}); parsed={parsed}",
            )
        except Exception as exc:
            last_err = str(exc).replace("\n", " ")
            continue

    elapsed = int((time.perf_counter() - t1) * 1000)
    return ProbeResult(
        model=model,
        location=location,
        smoke_ok=True,
        multimodal_structured_ok=False,
        thought_summary_ok=False,
        latency_ms=elapsed,
        prompt_tokens=0,
        output_tokens=0,
        thought_tokens=0,
        notes=f"Structured/thinking probe failed: {last_err[:140]}",
    )


def main() -> None:
    png_bytes = make_synthetic_probe_png()
    results: list[ProbeResult] = []
    for model in CANDIDATE_MODELS:
        for location in CANDIDATE_LOCATIONS:
            res = probe_one(model, location, png_bytes)
            results.append(res)

    print("| Model | Location | Smoke | Vision+JSON | Thoughts | Latency (ms) | Tokens (in/out/thought) | Notes |")
    print("| :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- |")
    for r in results:
        print(
            f"| `{r.model}` | `{r.location}` | "
            f"{'PASS' if r.smoke_ok else 'FAIL'} | "
            f"{'PASS' if r.multimodal_structured_ok else 'FAIL'} | "
            f"{'YES' if r.thought_summary_ok else 'NO'} | "
            f"{r.latency_ms} | {r.prompt_tokens}/{r.output_tokens}/{r.thought_tokens} | {r.notes} |"
        )

    passing = [r for r in results if r.smoke_ok and r.multimodal_structured_ok]
    if passing:
        # Prefer CANDIDATE_MODELS order, and asia-south1 before global if both pass
        best = passing[0]
        print(
            f"\nRECOMMENDED: GEMINI_MODEL_PRIMARY={best.model} "
            f"GOOGLE_CLOUD_LOCATION={best.location} "
            f"(thought_summary={best.thought_summary_ok})"
        )
    else:
        print("\nRECOMMENDED: NONE_PASSED - check model availability/ADC")


if __name__ == "__main__":
    main()
