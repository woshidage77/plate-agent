import asyncio
from types import SimpleNamespace

from agent.vlm_verify import VLMConfig, verify_plate_with_vlm


class FakeCompletions:
    def __init__(self, content: str) -> None:
        self.content = content

    async def create(self, **kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))]
        )


def fake_client(content: str):
    return SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions(content))
    )


def enabled_config() -> VLMConfig:
    return VLMConfig(
        api_key="test-key",
        base_url="https://example.invalid/v1",
        model="test-vision-model",
        timeout_seconds=1,
        min_confidence=0.85,
    )


def test_vlm_is_disabled_without_complete_config(tmp_path) -> None:
    image = tmp_path / "plate.jpg"
    image.write_bytes(b"not-decoded-by-client")
    result = asyncio.run(verify_plate_with_vlm(
        image_path=str(image),
        ocr_plate="京A12345",
        candidates=[],
        config=VLMConfig(api_key="", base_url="", model=""),
    ))
    assert result["status"] == "unavailable"
    assert result["verified"] is False


def test_vlm_accepts_only_valid_high_confidence_json(tmp_path) -> None:
    image = tmp_path / "plate.jpg"
    image.write_bytes(b"image-bytes")
    result = asyncio.run(verify_plate_with_vlm(
        image_path=str(image),
        ocr_plate="鲁P33445",
        candidates=[],
        config=enabled_config(),
        client=fake_client(
            '{"status":"verified","plate_number":"晋P33445",'
            '"confidence":0.93,"reason":"pixels match"}'
        ),
    ))
    assert result["status"] == "verified"
    assert result["plate_number"] == "晋P33445"


def test_vlm_low_confidence_fails_closed(tmp_path) -> None:
    image = tmp_path / "plate.jpg"
    image.write_bytes(b"image-bytes")
    result = asyncio.run(verify_plate_with_vlm(
        image_path=str(image),
        ocr_plate="鲁P33445",
        candidates=[],
        config=enabled_config(),
        client=fake_client(
            '{"status":"verified","plate_number":"晋P33445",'
            '"confidence":0.60,"reason":"unclear"}'
        ),
    ))
    assert result["status"] == "uncertain"
    assert result["verified"] is False


def test_vlm_malformed_response_fails_closed(tmp_path) -> None:
    image = tmp_path / "plate.jpg"
    image.write_bytes(b"image-bytes")
    result = asyncio.run(verify_plate_with_vlm(
        image_path=str(image),
        ocr_plate="鲁P33445",
        candidates=[],
        config=enabled_config(),
        client=fake_client("not json"),
    ))
    assert result["status"] == "error"
    assert result["verified"] is False
