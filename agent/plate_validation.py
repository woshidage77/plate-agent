"""Deterministic plate-number normalization and structural validation.

The validator intentionally implements the subset used by the current PoC:
Chinese province prefix + Latin letter + 5 or 6 alphanumeric characters.
It is a safety gate, not a replacement for an authoritative vehicle registry.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass


PROVINCE_ABBREVIATIONS = frozenset(
    "京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤川青藏琼宁"
)
_LETTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_ALPHANUMERIC = _LETTERS | frozenset("0123456789")


@dataclass(frozen=True)
class PlateValidationResult:
    """Structured result used by Graph state, API output, and tests."""

    valid: bool
    normalized: str
    code: str
    message: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def normalize_plate_number(value: object) -> str:
    """Normalize harmless separators without guessing missing characters."""

    if value is None:
        return ""
    text = str(value).strip().upper()
    return "".join(ch for ch in text if not ch.isspace() and ch not in {"·", "-"})


def validate_plate_number(value: object) -> PlateValidationResult:
    """Validate the structural rules needed before review or blacklist lookup."""

    plate = normalize_plate_number(value)
    if not plate:
        return PlateValidationResult(False, plate, "empty", "车牌号为空")

    if len(plate) not in {7, 8}:
        return PlateValidationResult(
            False,
            plate,
            "invalid_length",
            f"车牌长度应为7或8位，实际为{len(plate)}位",
        )

    if plate[0] not in PROVINCE_ABBREVIATIONS:
        return PlateValidationResult(
            False,
            plate,
            "invalid_province",
            f"首字符不是合法省份简称: {plate[0]}",
        )

    if plate[1] not in _LETTERS:
        return PlateValidationResult(
            False,
            plate,
            "invalid_region_code",
            f"第二位应为大写字母: {plate[1]}",
        )

    invalid_tail = [ch for ch in plate[2:] if ch not in _ALPHANUMERIC]
    if invalid_tail:
        return PlateValidationResult(
            False,
            plate,
            "invalid_tail",
            f"后续字符包含非法字符: {''.join(invalid_tail)}",
        )

    return PlateValidationResult(True, plate, "ok", "车牌格式合法")
