from eval.evaluator import _levenshtein_distance, _nearest_rank_percentile


def test_levenshtein_counts_substitution() -> None:
    assert _levenshtein_distance("晋P33445", "鲁P33445") == 1


def test_levenshtein_counts_missing_character() -> None:
    assert _levenshtein_distance("冀N0112", "冀N00112") == 1


def test_levenshtein_counts_empty_prediction() -> None:
    assert _levenshtein_distance("", "青S11223") == 7


def test_nearest_rank_p95() -> None:
    assert _nearest_rank_percentile([10, 20, 30, 40, 50], 0.95) == 50
