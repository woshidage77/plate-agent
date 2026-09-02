from pathlib import Path

from agent.tools.preprocess import _derived_image_path


def test_derived_image_path_preserves_jpeg_suffix() -> None:
    assert Path(_derived_image_path("folder/plate.jpeg", "gray")) == Path(
        "folder/plate_gray.jpeg"
    )


def test_derived_image_path_supports_png() -> None:
    assert _derived_image_path("plate.png", "edges") == "plate_edges.png"


def test_derived_image_path_adds_suffix_when_missing() -> None:
    assert _derived_image_path("plate", "blurred") == "plate_blurred.jpg"
