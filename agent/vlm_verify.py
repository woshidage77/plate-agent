"""Optional vision-language-model verifier with fail-closed semantics.

The verifier is provider-neutral as long as the provider exposes an
OpenAI-compatible multimodal chat-completions endpoint. It is disabled unless
all ``VLM_*`` settings are supplied. Any timeout, malformed JSON, invalid plate
format, or low model confidence returns a non-verified status so the graph can
route to human review.
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from .plate_validation import validate_plate_number


@dataclass(frozen=True)
class VLMConfig:
    api_key: str
    base_url: str
    model: str
    timeout_seconds: float = 20.0
    min_confidence: float = 0.85

    @property
    def enabled(self) -> bool:
        return bool(self.api_key and self.base_url and self.model)


def get_vlm_config() -> VLMConfig:
    """Read configuration at call time so tests and deployments can override it."""

    return VLMConfig(
        api_key=os.getenv("VLM_API_KEY", "").strip(),
        base_url=os.getenv("VLM_BASE_URL", "").strip(),
        model=os.getenv("VLM_MODEL", "").strip(),
        timeout_seconds=float(os.getenv("VLM_TIMEOUT_SECONDS", "20")),
        min_confidence=float(os.getenv("VLM_MIN_CONFIDENCE", "0.85")),
    )


def _image_data_url(image_path: str) -> str:
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"VLM image does not exist: {path}")
    mime_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _parse_json_object(raw_content: Any) -> dict[str, Any]:
    if not isinstance(raw_content, str):
        raise ValueError("VLM response content is not text")
    text = raw_content.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("VLM response must be a JSON object")
    return parsed


async def verify_plate_with_vlm(
    *,
    image_path: str,
    ocr_plate: str,
    candidates: list[dict[str, Any]],
    config: VLMConfig | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """Verify one cropped plate image and return a structured, gated result."""

    resolved_config = config or get_vlm_config()
    if not resolved_config.enabled:
        return {
            "status": "unavailable",
            "verified": False,
            "message": "VLM_* configuration is incomplete",
        }

    prompt = (
        "You are verifying a Chinese vehicle plate from the attached cropped image. "
        "Use the pixels as primary evidence. OCR and confusion candidates are hints only. "
        "Return one JSON object with exactly these fields: "
        "status ('verified' or 'uncertain'), plate_number (string), "
        "confidence (number 0..1), reason (short string). "
        f"OCR plate: {ocr_plate}. "
        f"Confusion candidates: {json.dumps(candidates, ensure_ascii=False)}"
    )

    try:
        data_url = _image_data_url(image_path)
        vlm_client = client or AsyncOpenAI(
            api_key=resolved_config.api_key,
            base_url=resolved_config.base_url,
        )
        response = await asyncio.wait_for(
            vlm_client.chat.completions.create(
                model=resolved_config.model,
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                }],
                temperature=0,
                max_tokens=300,
            ),
            timeout=resolved_config.timeout_seconds,
        )
        raw_content = response.choices[0].message.content
        parsed = _parse_json_object(raw_content)
        plate_validation = validate_plate_number(str(parsed.get("plate_number", "")))
        confidence = float(parsed.get("confidence", 0.0))
        model_status = str(parsed.get("status", "uncertain")).lower()
        verified = (
            model_status == "verified"
            and plate_validation.valid
            and confidence >= resolved_config.min_confidence
        )
        return {
            "status": "verified" if verified else "uncertain",
            "verified": verified,
            "plate_number": plate_validation.normalized,
            "confidence": confidence,
            "reason": str(parsed.get("reason", "")),
            "validation": plate_validation.to_dict(),
            "model": resolved_config.model,
        }
    except Exception as exc:
        return {
            "status": "error",
            "verified": False,
            "message": f"{type(exc).__name__}: {exc}",
        }
