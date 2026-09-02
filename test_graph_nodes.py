import asyncio
import tempfile
from pathlib import Path

from agent import graph_nodes


class DummyWriter:
    def __init__(self) -> None:
        self.parts: list[str] = []

    async def write_text(self, text: str) -> None:
        self.parts.append(text)


def test_cleanup_artifact_dir_only_removes_owned_temp_directory() -> None:
    artifact_dir = Path(tempfile.mkdtemp(prefix="plateagent_"))
    (artifact_dir / "artifact.jpg").write_bytes(b"generated")

    assert graph_nodes.cleanup_artifact_dir(str(artifact_dir)) is True
    assert not artifact_dir.exists()


def test_cleanup_artifact_dir_refuses_project_directory() -> None:
    project_dir = Path(__file__).parent.resolve()
    assert graph_nodes.cleanup_artifact_dir(str(project_dir)) is False
    assert project_dir.is_dir()


def test_validate_routes_invalid_plate_to_human() -> None:
    state = {
        "pipeline_status": "recognized",
        "final_plate": "TB66778",
        "recognize_chars": [
            {"char": ch, "confidence": 0.95} for ch in "TB66778"
        ],
    }

    result = asyncio.run(graph_nodes.validate_result_node(state, DummyWriter()))

    assert result["route_decision"] == "human"
    assert result["validation_result"]["code"] == "invalid_province"
    assert result["awaiting_human"] is True


def test_validate_routes_high_confidence_valid_plate_to_output() -> None:
    state = {
        "pipeline_status": "recognized",
        "final_plate": "京A12345",
        "recognize_chars": [
            {"char": ch, "confidence": 0.95} for ch in "京A12345"
        ],
    }

    result = asyncio.run(graph_nodes.validate_result_node(state, DummyWriter()))

    assert result["route_decision"] == "output"
    assert result["validation_result"]["valid"] is True


def test_validate_routes_medium_confidence_to_verify() -> None:
    chars = [{"char": ch, "confidence": 0.95} for ch in "晋P33445"]
    chars[0]["confidence"] = 0.70
    state = {
        "pipeline_status": "recognized",
        "final_plate": "晋P33445",
        "recognize_chars": chars,
    }

    result = asyncio.run(graph_nodes.validate_result_node(state, DummyWriter()))

    assert result["route_decision"] == "verify"
    assert result["awaiting_human"] is False


def test_confusion_candidates_do_not_replace_original(monkeypatch) -> None:
    monkeypatch.setattr(
        graph_nodes,
        "tool_lookup_confusion",
        lambda char: {
            "status": "ok",
            "candidates": [{"char": "鲁", "category": "province"}],
        },
    )
    async def unavailable_vlm(**kwargs):
        return {"status": "unavailable", "verified": False}

    monkeypatch.setattr(graph_nodes, "verify_plate_with_vlm", unavailable_vlm)
    state = {
        "final_plate": "晋P33445",
        "recognize_chars": [
            {"char": "晋", "confidence": 0.70, "needs_verify": True},
            *[
                {"char": ch, "confidence": 0.95, "needs_verify": False}
                for ch in "P33445"
            ],
        ],
    }

    result = asyncio.run(graph_nodes.llm_verify_node(state, DummyWriter()))

    assert result["final_plate"] == "晋P33445"
    assert result["verification_status"] == "unavailable"
    assert result["verification_candidates"][0]["candidates"][0]["char"] == "鲁"


def test_vlm_verified_plate_can_continue_to_output(monkeypatch) -> None:
    monkeypatch.setattr(
        graph_nodes,
        "tool_lookup_confusion",
        lambda char: {"status": "ok", "candidates": []},
    )

    async def verified_vlm(**kwargs):
        return {
            "status": "verified",
            "verified": True,
            "plate_number": "晋P33445",
            "confidence": 0.93,
        }

    monkeypatch.setattr(graph_nodes, "verify_plate_with_vlm", verified_vlm)
    state = {
        "image_path": "unused-in-mocked-test.jpg",
        "final_plate": "鲁P33445",
        "recognize_chars": [
            {"char": "鲁", "confidence": 0.70, "needs_verify": True},
            *[
                {"char": ch, "confidence": 0.95, "needs_verify": False}
                for ch in "P33445"
            ],
        ],
    }

    result = asyncio.run(graph_nodes.llm_verify_node(state, DummyWriter()))

    assert result["verification_status"] == "verified"
    assert result["final_plate"] == "晋P33445"
    assert result["awaiting_human"] is False


def test_valid_candidate_beats_longer_invalid_candidate() -> None:
    valid = {
        "plate_number": "京A12345",
        "valid_format": True,
        "avg_confidence": 0.70,
    }
    invalid = {
        "plate_number": "ABCDEFGHI",
        "valid_format": False,
        "avg_confidence": 0.99,
    }

    selected = max([invalid, valid], key=graph_nodes._ocr_candidate_score)

    assert selected is valid
