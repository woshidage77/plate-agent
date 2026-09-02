from pathlib import Path

import pytest
from fastapi import HTTPException

from server.routes.recognize import _resolve_path


def test_resolve_path_accepts_project_image() -> None:
    resolved = Path(_resolve_path("eval/dataset/test_plates/plate_001.jpg"))
    assert resolved.is_file()
    assert resolved.name == "plate_001.jpg"


def test_resolve_path_rejects_parent_traversal() -> None:
    with pytest.raises(HTTPException) as error:
        _resolve_path("../README.md")
    assert error.value.status_code == 400


def test_resolve_path_rejects_non_image() -> None:
    with pytest.raises(HTTPException) as error:
        _resolve_path("README.md")
    assert error.value.status_code == 400
