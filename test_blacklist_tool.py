from agent.knowledge import loader
from agent.tools.knowledge import tool_search_blacklist


def blacklist_record(plate_number: str) -> dict:
    return {
        "plate_number": plate_number,
        "type": "违章未处理",
        "date": "2024-01-01",
        "description": "demo",
        "status": "未处理",
        "source": "Demo JSON",
    }


class FakeKnowledgeBase:
    def __init__(self, candidates: list[dict]) -> None:
        self.candidates = candidates

    def search_blacklist(self, plate_number: str, n_results: int = 5) -> list[dict]:
        return self.candidates[:n_results]


def test_exact_json_record_is_authoritative_hit(monkeypatch) -> None:
    record = blacklist_record("京A12345")
    monkeypatch.setattr(loader, "find_blacklist_exact", lambda plate: record)

    result = tool_search_blacklist("京A12345")

    assert result["status"] == "ok"
    assert result["hit"] is True
    assert result["records"] == [record]
    assert result["authority_source"] == "demo_json"


def test_similar_chroma_candidate_is_not_a_hit(monkeypatch) -> None:
    candidate = blacklist_record("苏E99999") | {"distance": 0.1}
    monkeypatch.setattr(loader, "find_blacklist_exact", lambda plate: None)
    monkeypatch.setattr(
        loader,
        "get_knowledge_base",
        lambda: FakeKnowledgeBase([candidate]),
    )

    result = tool_search_blacklist("京Z99999")

    assert result["status"] == "ok"
    assert result["hit"] is False
    assert result["records"] == []
    assert result["candidates"] == [candidate]
    assert result["candidate_source"] == "chromadb"


def test_invalid_plate_skips_blacklist_query(monkeypatch) -> None:
    monkeypatch.setattr(
        loader,
        "find_blacklist_exact",
        lambda plate: (_ for _ in ()).throw(AssertionError("must not query")),
    )

    result = tool_search_blacklist("TB66778")

    assert result["status"] == "invalid"
    assert result["hit"] is False


def test_authority_failure_is_not_reported_as_no_hit(monkeypatch) -> None:
    def fail(_plate: str):
        raise OSError("demo JSON unavailable")

    monkeypatch.setattr(loader, "find_blacklist_exact", fail)

    result = tool_search_blacklist("京A12345")

    assert result["status"] == "error"
    assert result["hit"] is False
    assert "事实源查询失败" in result["message"]
