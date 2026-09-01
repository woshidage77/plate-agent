from agent.knowledge.loader import KnowledgeBase, SimpleChineseEmbedding


class FakeBlacklistCollection:
    def __init__(self, metadata: dict, document: str):
        self.metadata = metadata
        self.document = document
        self.query_kwargs = None

    def count(self) -> int:
        return 1

    def query(self, **kwargs) -> dict:
        self.query_kwargs = kwargs
        return {
            "ids": [["bl_0"]],
            "metadatas": [[self.metadata]],
            "documents": [[self.document]],
            "distances": [[0.25]],
        }


def make_knowledge_base(collection: FakeBlacklistCollection) -> KnowledgeBase:
    knowledge_base = KnowledgeBase.__new__(KnowledgeBase)
    knowledge_base._initialized = True
    knowledge_base._blacklist = collection
    return knowledge_base


def base_metadata() -> dict:
    return {
        "plate_number": "京A12345",
        "type": "违章未处理",
        "date": "2024-11-15",
        "status": "未处理",
        "source": "交管系统",
    }


def test_search_blacklist_returns_description_from_metadata() -> None:
    metadata = base_metadata()
    metadata["description"] = "metadata description"
    collection = FakeBlacklistCollection(metadata, "描述：legacy description。来源：交管系统。")

    records = make_knowledge_base(collection).search_blacklist("京A12345")

    assert records[0]["description"] == "metadata description"
    assert collection.query_kwargs["include"] == [
        "metadatas",
        "documents",
        "distances",
    ]


def test_search_blacklist_falls_back_to_legacy_document() -> None:
    collection = FakeBlacklistCollection(
        base_metadata(),
        "车牌号：京A12345。类型：违章未处理。描述：legacy description。来源：交管系统。",
    )

    records = make_knowledge_base(collection).search_blacklist("京A12345")

    assert records[0]["description"] == "legacy description"


def test_search_blacklist_handles_missing_description() -> None:
    collection = FakeBlacklistCollection(base_metadata(), "车牌号：京A12345。")

    records = make_knowledge_base(collection).search_blacklist("京A12345")

    assert records[0]["description"] == ""


def test_prepare_embedding_vocab_keeps_query_dimension_stable() -> None:
    knowledge_base = KnowledgeBase.__new__(KnowledgeBase)
    knowledge_base._embed_fn = SimpleChineseEmbedding()

    knowledge_base._prepare_embedding_vocab()
    embeddings = knowledge_base._embed_fn(["车牌号 京A12345 违章 黑名单"])

    assert knowledge_base._embed_fn._vocab_size > 0
    assert len(embeddings[0]) == knowledge_base._embed_fn._vocab_size
