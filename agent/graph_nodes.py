"""PlateAgent graph nodes with explicit OCR, validation, and review states."""
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict

import cv2

from trpc_agent_sdk.dsl.graph import (
    STATE_KEY_LAST_RESPONSE,
    AsyncEventWriter,
    interrupt,
)

from .graph_state import PlateState
from .plate_validation import normalize_plate_number, validate_plate_number
from .telemetry import trace_node
from .vlm_verify import verify_plate_with_vlm
from .tools.preprocess import (
    tool_gaussian_blur,
    tool_grayscale,
    tool_binarize_otsu,
    tool_edge_detect_canny,
)
from .tools.locate import (
    tool_morphology_locate,
    tool_color_locate,
)
from .tools.segment import tool_vertical_projection
from .tools.recognize import tool_tesseract_ocr
from .tools.knowledge import tool_search_blacklist, tool_lookup_confusion

logger = logging.getLogger(__name__)


_ARTIFACT_PREFIX = "plateagent_"


def cleanup_artifact_dir(artifact_dir: str) -> bool:
    """Remove only a PlateAgent-owned directory under the system temp root."""

    if not artifact_dir:
        return False
    candidate = Path(artifact_dir).resolve()
    temp_root = Path(tempfile.gettempdir()).resolve()
    try:
        relative = candidate.relative_to(temp_root)
    except ValueError:
        logger.error("Refusing to clean artifact directory outside temp root: %s", candidate)
        return False
    if not relative.parts or not candidate.name.startswith(_ARTIFACT_PREFIX):
        logger.error("Refusing to clean non-PlateAgent temp directory: %s", candidate)
        return False
    if candidate.is_dir():
        shutil.rmtree(candidate)
        return True
    return False


@trace_node("preprocess")
async def preprocess_node(state: PlateState, async_writer: AsyncEventWriter) -> Dict[str, Any]:
    img = state.get("image_path", "")
    if not img:
        return {
            "preprocess_output": "",
            "pipeline_status": "error",
            "error_stage": "preprocess",
            "error_message": "no image path",
        }

    await async_writer.write_text("[Preprocess] starting...\n")

    artifact_dir = tempfile.mkdtemp(prefix=_ARTIFACT_PREFIX)
    source_path = Path(img)
    working_suffix = source_path.suffix.lower() or ".jpg"
    working_original = str(Path(artifact_dir) / f"input{working_suffix}")
    source_image = cv2.imread(img)
    if source_image is None:
        cleanup_artifact_dir(artifact_dir)
        return {
            "preprocess_output": "",
            "pipeline_status": "error",
            "error_stage": "preprocess",
            "error_message": f"cannot decode image: {img}",
            "artifacts_cleaned": True,
        }
    try:
        shutil.copy2(source_path, working_original)
    except OSError as exc:
        cleanup_artifact_dir(artifact_dir)
        return {
            "preprocess_output": "",
            "pipeline_status": "error",
            "error_stage": "preprocess",
            "error_message": f"cannot stage image: {exc}",
            "artifacts_cleaned": True,
        }

    steps = [
        ("blurred", "Gaussian blur", lambda p: tool_gaussian_blur(p)),
        ("gray", "Grayscale", lambda p: tool_grayscale(p)),
        ("binary", "Binarize", lambda p: tool_binarize_otsu(p)),
        ("edges", "Canny edges", lambda p: tool_edge_detect_canny(p)),
    ]

    current_path = working_original
    artifacts: dict[str, str] = {
        "source": img,
        "working_original": working_original,
    }
    for artifact_name, step_name, step_fn in steps:
        await async_writer.write_text(f"  {step_name}... ")
        result = step_fn(current_path)
        if result.get("status") != "ok":
            await async_writer.write_text(f"failed: {result.get('message', '')}\n")
            cleanup_artifact_dir(artifact_dir)
            return {
                "preprocess_output": "",
                "preprocess_artifacts": artifacts,
                "artifact_dir": "",
                "artifacts_cleaned": True,
                "pipeline_status": "error",
                "error_stage": "preprocess",
                "error_message": result.get("message", f"{step_name} failed"),
            }
        current_path = result["output_path"]
        artifacts[artifact_name] = current_path
        await async_writer.write_text("done\n")

    await async_writer.write_text(f"[Preprocess] done -> {current_path}\n")
    return {
        "preprocess_output": current_path,
        "preprocess_artifacts": artifacts,
        "artifact_dir": artifact_dir,
        "artifacts_cleaned": False,
        "pipeline_status": "preprocessed",
    }


@trace_node("locate")
async def locate_node(state: PlateState, async_writer: AsyncEventWriter) -> Dict[str, Any]:
    detector_path = state.get("preprocess_output", "")
    artifacts = state.get("preprocess_artifacts", {})
    original_path = artifacts.get("working_original") or state.get("image_path", "")
    if not detector_path or not original_path:
        return {
            "locate_output": "",
            "locate_status": "error",
            "pipeline_status": "error",
            "error_stage": "locate",
            "error_message": "missing detector image or original image",
        }

    await async_writer.write_text("[Locate] starting...\n")
    await async_writer.write_text("  Morphology locate... ")
    morph_result = tool_morphology_locate(detector_path)
    if morph_result.get("status") != "ok":
        await async_writer.write_text("failed\n")
        return {
            "locate_output": original_path,
            "locate_status": "fallback_morphology_error",
            "pipeline_status": "located_with_fallback",
        }
    candidates = morph_result.get("candidates", [])
    await async_writer.write_text(f"candidates: {len(candidates)}\n")
    if not candidates:
        await async_writer.write_text("[Locate] no candidates found; using original image\n")
        return {
            "locate_output": original_path,
            "locate_status": "fallback_no_candidates",
            "pipeline_status": "located_with_fallback",
        }

    await async_writer.write_text("  HSV refine... ")
    # Candidate coordinates come from a same-size detector image, but the crop
    # must be taken from the original color image so HSV information is intact.
    color_result = tool_color_locate(original_path, candidates)
    if color_result.get("status") != "ok":
        await async_writer.write_text("failed\n")
        return {
            "locate_output": original_path,
            "locate_status": "fallback_color_error",
            "pipeline_status": "located_with_fallback",
        }

    locate_output = color_result["output_path"]
    plate_color = color_result.get("plate_color", "unknown")
    await async_writer.write_text(f"done (color: {plate_color})\n")
    await async_writer.write_text(f"[Locate] done -> {locate_output}\n")
    return {
        "locate_output": locate_output,
        "locate_region": color_result.get("plate_region", {}),
        "locate_status": "cropped",
        "pipeline_status": "located",
    }


@trace_node("segment")
async def segment_node(state: PlateState, async_writer: AsyncEventWriter) -> Dict[str, Any]:
    image_path = state.get("locate_output", "")
    if not image_path:
        return {"segment_chars": [], STATE_KEY_LAST_RESPONSE: "Error: no locate output"}

    await async_writer.write_text("[Segment] vertical projection... ")
    proj_result = tool_vertical_projection(image_path)
    if proj_result.get("status") != "ok":
        await async_writer.write_text("failed\n")
        return {"segment_chars": []}

    char_images = proj_result.get("char_images", [])
    char_count = proj_result.get("char_count", 0)
    await async_writer.write_text(f"{char_count} characters\n")
    return {"segment_chars": char_images}


def _make_blurred_copy(image_path: str) -> str:
    """Create a lightly blurred OCR variant without ever aliasing the input."""
    img = cv2.imread(image_path)
    if img is None:
        return ""
    blurred = cv2.GaussianBlur(img, (5, 5), 0)
    base, ext = os.path.splitext(image_path)
    out = f"{base}_ocr_blur{ext or '.jpg'}"
    cv2.imwrite(out, blurred)
    return out


def _expand_ocr_chars(ocr_result: dict, plate_number: str) -> list[dict[str, Any]]:
    """Expand Tesseract word/token confidence into an honest per-char view.

    Tesseract ``image_to_data`` provides token-level rather than true
    character-level confidence. Repeating a token confidence is imperfect but
    keeps indices aligned and records the confidence source explicitly.
    """

    expanded: list[dict[str, Any]] = []
    for token in ocr_result.get("chars", []):
        token_text = normalize_plate_number(token.get("char", ""))
        confidence = float(token.get("confidence", 0.0))
        for char in token_text:
            expanded.append({
                "char": char,
                "confidence": confidence,
                "confidence_source": "tesseract_token",
            })

    if "".join(item["char"] for item in expanded) != plate_number:
        fallback_confidence = float(ocr_result.get("avg_confidence", 0.0))
        expanded = [
            {
                "char": char,
                "confidence": fallback_confidence,
                "confidence_source": "tesseract_average",
            }
            for char in plate_number
        ]

    return expanded


def _ocr_candidate(source: str, result: dict) -> dict[str, Any]:
    plate = normalize_plate_number(result.get("plate_number", ""))
    validation = validate_plate_number(plate)
    return {
        "source": source,
        "status": result.get("status", "error"),
        "plate_number": plate,
        "raw_ocr": result.get("raw_ocr", ""),
        "avg_confidence": float(result.get("avg_confidence", 0.0)),
        "valid_format": validation.valid,
        "validation_code": validation.code,
    }


def _ocr_candidate_score(candidate: dict[str, Any]) -> tuple[int, int, float]:
    """Prefer valid structure, then plausible length, then OCR confidence."""

    plate = candidate.get("plate_number", "")
    length_gap = min(abs(len(plate) - 7), abs(len(plate) - 8)) if plate else 99
    return (
        1 if candidate.get("valid_format") else 0,
        -length_gap,
        float(candidate.get("avg_confidence", 0.0)),
    )


@trace_node("recognize")
async def recognize_node(state: PlateState, async_writer: AsyncEventWriter) -> Dict[str, Any]:
    original_input = state.get("image_path", "")
    located_input = state.get("locate_output") or original_input
    if not original_input:
        return {
            "recognize_chars": [],
            "needs_llm_verify": False,
            "pipeline_status": "error",
            "error_stage": "recognize",
            "error_message": "no OCR input image",
        }

    await async_writer.write_text(
        f"[Recognize] Tesseract OCR candidates: original={original_input}, "
        f"located={located_input}\n"
    )

    # Localization is a useful OCR candidate, not an infallible crop. Keeping
    # the original-image candidate prevents a tight contour from silently
    # deleting the province character. A blurred fallback is paid for only
    # when neither first-pass candidate has a valid plate structure.
    raw_results = {"original": tool_tesseract_ocr(original_input)}
    if os.path.abspath(located_input) != os.path.abspath(original_input):
        raw_results["located"] = tool_tesseract_ocr(located_input)

    first_candidates = [
        _ocr_candidate(source, result)
        for source, result in raw_results.items()
        if result.get("status") == "ok"
    ]
    blurred_path = ""
    if not any(candidate["valid_format"] for candidate in first_candidates):
        blurred_path = _make_blurred_copy(original_input)
        if blurred_path:
            raw_results["original_blurred"] = tool_tesseract_ocr(blurred_path)

    candidates = [
        _ocr_candidate(source, result)
        for source, result in raw_results.items()
        if result.get("status") == "ok"
    ]

    if blurred_path:
        try:
            os.remove(blurred_path)
        except OSError as exc:
            logger.warning("Failed to remove OCR variant %s: %s", blurred_path, exc)

    if not candidates:
        error_message = "; ".join(
            str(result.get("message", "OCR failed")) for result in raw_results.values()
        )
        await async_writer.write_text(f"[Recognize] OCR failed: {error_message}\n")
        return {
            "recognize_chars": [],
            "needs_llm_verify": False,
            "ocr_candidates": [],
            "ocr_plate": "",
            "final_plate": "",
            "pipeline_status": "error",
            "error_stage": "recognize",
            "error_message": error_message,
        }

    selected = max(candidates, key=_ocr_candidate_score)
    source = selected["source"]
    ocr_result = raw_results[source]
    plate_number = selected["plate_number"]
    avg_conf = selected["avg_confidence"]

    await async_writer.write_text(
        f"  Using {source}: {plate_number} "
        f"(valid={selected['valid_format']}, conf={avg_conf:.2%})\n"
    )

    ocr_chars = _expand_ocr_chars(ocr_result, plate_number)

    needs_verify = False
    recognize_chars = []
    for ocr_char in ocr_chars:
        char = ocr_char["char"]
        conf = ocr_char["confidence"]
        char_needs = conf < 0.85
        if char_needs:
            needs_verify = True
        recognize_chars.append({
            "char": char,
            "confidence": conf,
            "needs_verify": char_needs,
            "confidence_source": ocr_char.get("confidence_source", "unknown"),
        })
        status = " [verify]" if char_needs else ""
        await async_writer.write_text(f"    char {char} (conf: {conf:.2f}){status}\n")

    if needs_verify:
        await async_writer.write_text("[Recognize] low confidence chars found, will verify\n")

    return {
        "ocr_plate": plate_number,
        "ocr_source": source,
        "ocr_candidates": candidates,
        "recognize_chars": recognize_chars,
        "needs_llm_verify": needs_verify,
        "final_plate": plate_number,
        "pipeline_status": "recognized",
    }


@trace_node("validate")
async def validate_result_node(
    state: PlateState,
    async_writer: AsyncEventWriter,
) -> Dict[str, Any]:
    """Apply deterministic format and confidence gates before business use."""

    if state.get("pipeline_status") == "error":
        return {
            "route_decision": "error",
            "validation_result": validate_plate_number("").to_dict(),
            "awaiting_human": False,
        }

    validation = validate_plate_number(state.get("final_plate", ""))
    recognize_chars = state.get("recognize_chars", [])
    very_low = [
        item for item in recognize_chars if float(item.get("confidence", 0.0)) < 0.5
    ]
    needs_verify = any(
        float(item.get("confidence", 0.0)) < 0.85 for item in recognize_chars
    )

    if not validation.valid:
        route_decision = "human"
        review_reason = f"invalid_format:{validation.code}"
    elif very_low:
        route_decision = "human"
        review_reason = "very_low_confidence"
    elif needs_verify:
        route_decision = "verify"
        review_reason = "low_confidence"
    else:
        route_decision = "output"
        review_reason = ""

    await async_writer.write_text(
        f"[Validate] valid={validation.valid} route={route_decision} "
        f"code={validation.code}\n"
    )
    return {
        "final_plate": validation.normalized,
        "validation_result": validation.to_dict(),
        "route_decision": route_decision,
        "low_confidence_chars": very_low,
        "awaiting_human": route_decision == "human",
        "review_reason": review_reason,
        "pipeline_status": "validated" if validation.valid else "review_required",
    }


@trace_node("human_review")
async def human_review_node(state: PlateState, async_writer: AsyncEventWriter) -> Dict[str, Any]:
    """Pause the graph and resume only with an explicit human decision."""

    recognize_chars = state.get("recognize_chars", [])
    low_conf_chars = [
        {
            "index": index,
            "char": item.get("char", "?"),
            "confidence": float(item.get("confidence", 0.0)),
        }
        for index, item in enumerate(recognize_chars)
        if float(item.get("confidence", 0.0)) < 0.5
    ]

    payload = {
        "title": "Plate review required",
        "reason": state.get("review_reason", "uncertain_result"),
        "image_path": state.get("locate_output") or state.get("image_path", ""),
        "ocr_plate": state.get("ocr_plate", ""),
        "current_plate": state.get("final_plate", ""),
        "validation": state.get("validation_result", {}),
        "low_confidence_chars": low_conf_chars,
        "verification_candidates": state.get("verification_candidates", []),
        "artifact_dir": state.get("artifact_dir", ""),
        "instruction": "Return {'status':'approved','corrected_plate':'京A12345'} or {'status':'rejected'}",
    }

    await async_writer.write_text(
        f"[HumanReview] paused: {payload['reason']} plate={payload['current_plate']}\n"
    )
    decision = interrupt(payload)

    status = "rejected"
    corrected_plate = ""
    if isinstance(decision, dict):
        status = str(decision.get("status", "approved")).strip().lower()
        corrected_plate = str(decision.get("corrected_plate", ""))
    elif isinstance(decision, str):
        corrected_plate = decision
        status = "approved" if corrected_plate.strip() else "rejected"

    if status != "approved":
        return {
            "final_plate": "",
            "awaiting_human": False,
            "review_status": "rejected",
            "pipeline_status": "review_rejected",
            "error_stage": "human_review",
            "error_message": "human reviewer rejected the recognition result",
        }

    validation = validate_plate_number(corrected_plate)
    if not validation.valid:
        return {
            "final_plate": "",
            "validation_result": validation.to_dict(),
            "awaiting_human": False,
            "review_status": "invalid_response",
            "pipeline_status": "review_invalid",
            "error_stage": "human_review",
            "error_message": validation.message,
        }

    return {
        "final_plate": validation.normalized,
        "validation_result": validation.to_dict(),
        "awaiting_human": False,
        "review_status": "approved",
        "pipeline_status": "human_verified",
    }


@trace_node("llm_verify")
async def llm_verify_node(state: PlateState, async_writer: AsyncEventWriter) -> Dict[str, Any]:
    """Collect confusion candidates, then optionally ask a configured VLM."""

    recognize_chars = state.get("recognize_chars", [])
    final_plate = state.get("final_plate", "")

    if not recognize_chars:
        return {
            "final_plate": final_plate,
            "verification_status": "review_required",
            "awaiting_human": True,
            "review_reason": "missing_character_evidence",
        }

    await async_writer.write_text("[Verify] RAG confusion check...\n")
    verification_candidates: list[dict[str, Any]] = []

    for i, r in enumerate(recognize_chars):
        char = r.get("char", "?")
        confidence = r.get("confidence", 0.0)

        if r.get("needs_verify"):
            try:
                confusion_result = tool_lookup_confusion(char)
                if confusion_result.get("status") == "ok" and confusion_result.get("candidates"):
                    candidates = confusion_result["candidates"]
                    await async_writer.write_text(
                        f"  char[{i}] '{char}' conf={confidence:.2f} -> candidates: "
                        f"{', '.join(c['char'] for c in candidates)}\n"
                    )
                    verification_candidates.append({
                        "index": i,
                        "original": char,
                        "confidence": confidence,
                        "candidates": candidates,
                    })
            except Exception as e:
                logger.warning("Confusion lookup failed: %s", e)

    image_path = state.get("locate_output") or state.get("image_path", "")
    vlm_result = await verify_plate_with_vlm(
        image_path=image_path,
        ocr_plate=final_plate,
        candidates=verification_candidates,
    )
    if vlm_result.get("verified"):
        verified_plate = str(vlm_result.get("plate_number", ""))
        validation = validate_plate_number(verified_plate)
        await async_writer.write_text(
            f"[Verify] VLM verified {validation.normalized} "
            f"(confidence={float(vlm_result.get('confidence', 0.0)):.2f})\n"
        )
        return {
            "final_plate": validation.normalized,
            "validation_result": validation.to_dict(),
            "verification_candidates": verification_candidates,
            "verification_status": "verified",
            "vlm_result": vlm_result,
            "awaiting_human": False,
            "review_reason": "",
            "pipeline_status": "vlm_verified",
        }

    vlm_status = str(vlm_result.get("status", "error"))
    await async_writer.write_text(
        f"[Verify] VLM {vlm_status}; candidates remain advisory; routing to human review\n"
    )
    return {
        "final_plate": final_plate,
        "verification_candidates": verification_candidates,
        "verification_status": vlm_status,
        "vlm_result": vlm_result,
        "awaiting_human": True,
        "review_reason": f"vlm_{vlm_status}",
        "pipeline_status": "review_required",
    }


@trace_node("format_output")
async def format_output_node(state: PlateState, async_writer: AsyncEventWriter) -> Dict[str, Any]:
    plate = state.get("final_plate", "")
    artifact_dir = state.get("artifact_dir", "")

    if state.get("pipeline_status") == "error":
        message = state.get("error_message", "recognition pipeline failed")
        final_output = f"Error: {message}"
        await async_writer.write_text(f"\n{final_output}\n")
        cleaned = cleanup_artifact_dir(artifact_dir)
        return {
            STATE_KEY_LAST_RESPONSE: final_output,
            "blacklist_result": {"status": "skipped", "hit": False, "records": []},
            "artifact_dir": "" if cleaned else artifact_dir,
            "artifacts_cleaned": cleaned,
        }

    validation = validate_plate_number(plate)
    if state.get("awaiting_human") or not validation.valid:
        reason = state.get("review_reason") or validation.message
        final_output = f"Review required: {reason}"
        await async_writer.write_text(f"\n{final_output}\n")
        cleaned = cleanup_artifact_dir(artifact_dir)
        return {
            STATE_KEY_LAST_RESPONSE: final_output,
            "validation_result": validation.to_dict(),
            "pipeline_status": "review_required",
            "blacklist_result": {"status": "skipped", "hit": False, "records": []},
            "artifact_dir": "" if cleaned else artifact_dir,
            "artifacts_cleaned": cleaned,
        }

    plate = validation.normalized

    blacklist_msg = ""
    blacklist_result = tool_search_blacklist(plate)
    if blacklist_result.get("status") == "error":
        blacklist_msg = f"\n\nBlacklist query error: {blacklist_result.get('message', '')}"
    elif blacklist_result.get("hit"):
        records = blacklist_result.get("records", [])
        for rec in records[:3]:
            blacklist_msg += (
                f"\n  [{rec['type']}] {rec['plate_number']}"
                f" - {rec['description']} ({rec['status']})"
            )
        blacklist_msg = f"\n\nBlacklist hit ({len(records)}): {blacklist_msg}"

    final_output = f"Result: {plate}{blacklist_msg}"

    await async_writer.write_text(f"\n{'='*40}\n{final_output}\n{'='*40}\n")
    cleaned = cleanup_artifact_dir(artifact_dir)

    return {
        STATE_KEY_LAST_RESPONSE: final_output,
        "final_plate": plate,
        "validation_result": validation.to_dict(),
        "blacklist_result": blacklist_result,
        "pipeline_status": "completed",
        "artifact_dir": "" if cleaned else artifact_dir,
        "artifacts_cleaned": cleaned,
    }
