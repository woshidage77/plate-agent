from agent.plate_validation import normalize_plate_number, validate_plate_number


def test_normalize_plate_number_removes_harmless_separators() -> None:
    assert normalize_plate_number(" 京A·12345 ") == "京A12345"


def test_validate_standard_plate() -> None:
    result = validate_plate_number("晋P33445")

    assert result.valid is True
    assert result.code == "ok"
    assert result.normalized == "晋P33445"


def test_validate_new_energy_length() -> None:
    result = validate_plate_number("粤B123456")

    assert result.valid is True


def test_rejects_non_province_prefix() -> None:
    result = validate_plate_number("TB66778")

    assert result.valid is False
    assert result.code == "invalid_province"


def test_rejects_missing_characters() -> None:
    result = validate_plate_number("冀N0112")

    assert result.valid is False
    assert result.code == "invalid_length"


def test_rejects_empty_plate() -> None:
    result = validate_plate_number("")

    assert result.valid is False
    assert result.code == "empty"
