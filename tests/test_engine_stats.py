from __future__ import annotations

import json
import subprocess
import tempfile
from types import SimpleNamespace

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.core.keyword_index import KeywordIndex
from knowledgeforge.core.memory_registry import MemoryRegistry
from knowledgeforge.core.models import Chunk, MemoryCard


class _ExplodingStore:
    def collection_counts(self) -> dict[str, int]:
        return {"documents": 11, "codebase": 7, "discoveries": 5}

    def count(self, collection: str) -> int:
        raise AssertionError(f"Chroma count should not be used for stats: {collection}")


class _FakeKeywordIndex:
    def __init__(self) -> None:
        self.counts = {
            "documents": 11,
            "codebase": 7,
            "discoveries": 3,
            "conversations": 5,
            "facts": 2,
            "runbooks": 4,
            "project_overviews": 6,
            "memory_cards": 8,
        }

    def count(self, collection: str) -> int:
        return self.counts.get(collection, 0)

    def collection_counts(self) -> dict[str, int]:
        return self.counts


class _FakeEmbedder:
    model_name = "openai/text-embedding-3-small"
    _dimension = 1536

    def _resolved_provider(self) -> str:
        return "openrouter"


class _FakeMemoryRegistry:
    def count(self) -> int:
        return 9


class _ExplodingEmbedder(_FakeEmbedder):
    def embed_query(self, query: str) -> list[float]:
        raise AssertionError("Keyword-only search should not embed queries")


class _ExplodingKeywordIndex:
    def search(self, **kwargs):
        raise AssertionError("Disabled document collection should not be searched")


class _SearchKeywordIndex:
    def informative_term_weights(self, query_terms, max_df_fraction, max_df_count):
        return {term: 1.0 for term in query_terms}, len(query_terms)

    def search_global(self, *args, **kwargs):
        return [
            {
                "chunk_id": "doc_1",
                "bm25": -1.0,
                "collection": "documents",
                "content": "A markdown document about queue recovery.",
                "metadata": {
                    "file_path": "docs/queue.md",
                    "status": "active",
                    "trust_level": "T1",
                },
            }
        ]


def test_get_stats_uses_keyword_index_instead_of_chroma_counts() -> None:
    engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
    engine.config = SimpleNamespace(
        docs_collection="documents",
        code_collection="codebase",
        discoveries_collection="discoveries",
        conversations_collection="conversations",
        facts_collection="facts",
        runbooks_collection="runbooks",
        project_overviews_collection="project_overviews",
        memory_cards_collection="memory_cards",
        data_dir="/tmp/knowledgeforge",
        memory_registry_path="/tmp/knowledgeforge/memory.sqlite3",
        obsidian_vault_path="/tmp/vault",
        project_paths=[{"path": "/tmp/project", "name": "project"}],
    )
    engine.store = _ExplodingStore()
    engine.keyword_index = _FakeKeywordIndex()
    engine.embedder = _FakeEmbedder()
    engine.memory_registry = _FakeMemoryRegistry()

    stats = engine.get_stats()

    assert stats["collections"]["documents"] == 11
    assert stats["collections"]["codebase"] == 7
    assert stats["collection_parity"]["codebase"]["parity"] == "ok"
    assert stats["collection_parity"]["discoveries"]["parity"] == "drift"
    assert stats["total_chunks"] == sum(engine.keyword_index.counts.values())
    assert stats["embedding_provider"] == "openrouter"
    assert stats["embedding_dimension"] == 1536
    assert stats["memory_registry_cards"] == 9


def test_keyword_only_store_writes_sqlite_without_chroma_or_embeddings() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
        engine.config = SimpleNamespace(keyword_only_collections=["documents"])
        engine.store = _ExplodingStore()
        engine.keyword_index = KeywordIndex(f"{tmp_dir}/keyword.sqlite3")

        result = engine._store_chunk_list(
            "documents",
            [
                Chunk(
                    chunk_id="doc_1",
                    content="queue recovery notes",
                    file_path="docs/queue.md",
                    content_hash="hash-1",
                    chunk_index=1,
                    chunk_type="paragraph",
                )
            ],
        )

        assert result.files_processed == 1
        assert engine.keyword_index.count("documents") == 1
        assert engine.keyword_index.get_file_hash("documents", "docs/queue.md") == "hash-1"


def test_keyword_only_search_skips_vector_store_and_embeddings(tmp_path) -> None:
    engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
    engine.config = KnowledgeForgeConfig(
        data_dir=str(tmp_path),
        keyword_only_collections=["documents"],
        project_paths=[],
        facts_collection="facts",
        runbooks_collection="runbooks",
        project_overviews_collection="project_overviews",
        memory_cards_collection="memory_cards",
        docs_collection="documents",
        code_collection="codebase",
        discoveries_collection="discoveries",
        conversations_collection="conversations",
    )
    engine.store = _ExplodingStore()
    engine.keyword_index = _SearchKeywordIndex()
    engine.embedder = _ExplodingEmbedder()

    response = engine.search("queue", collections=["documents"], max_results=1)

    assert response.total_results == 1
    assert response.results[0].collection == "documents"
    assert response.results[0].score == 1.0


def test_project_search_is_case_insensitive_for_memory_cards() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
        engine.config = KnowledgeForgeConfig(
            data_dir=tmp_dir,
            documents_enabled=False,
            keyword_only_collections=["memory_cards"],
            project_paths=[{"path": f"{tmp_dir}/wellnessreachai", "name": "WellnessReachAI"}],
            facts_collection="facts",
            runbooks_collection="runbooks",
            project_overviews_collection="project_overviews",
            memory_cards_collection="memory_cards",
            docs_collection="documents",
            code_collection="codebase",
            discoveries_collection="discoveries",
            conversations_collection="conversations",
        )
        engine.store = _ExplodingStore()
        engine.keyword_index = KeywordIndex(f"{tmp_dir}/keyword.sqlite3")
        engine.embedder = _ExplodingEmbedder()
        engine.keyword_index.upsert_chunks(
            "memory_cards",
            ["card_1"],
            ["Epismo workflow queue details"],
            [
                {
                    "card_id": "card-1",
                    "type": "decision",
                    "project": "wellnessreachai",
                    "project_name": "wellnessreachai",
                    "status": "active_unverified",
                    "trust_level": "T3",
                    "title": "Epismo workflow queue",
                    "file_path": "memory://card-1",
                }
            ],
        )

        response = engine.search_memory_cards(
            "epismo workflow",
            project="wellnessreachAI",
            max_results=1,
            min_score_threshold=0,
        )

        assert response.total_results == 1
        assert response.results[0].metadata["project"] == "wellnessreachai"


def test_memory_registry_list_project_filter_is_case_insensitive() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        registry = MemoryRegistry(f"{tmp_dir}/memory.sqlite3")
        registry.upsert_card(
            MemoryCard(
                type="decision",
                project="wellnessreachai",
                title="Use workflow queue",
                body="Queue Epismo workflow runs.",
                status="active_unverified",
                confidence="medium",
                source_date="2026-06-01",
            )
        )

        cards = registry.list_cards(project="WellnessReachAI", limit=6)

        assert len(cards) == 1
        assert cards[0].project == "wellnessreachai"


def test_documents_disabled_document_search_returns_empty_without_embedding() -> None:
    engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
    engine.config = SimpleNamespace(
        documents_enabled=False,
        keyword_only_collections=["documents"],
        project_paths=[],
        facts_collection="facts",
        runbooks_collection="runbooks",
        project_overviews_collection="project_overviews",
        memory_cards_collection="memory_cards",
        docs_collection="documents",
        code_collection="codebase",
        discoveries_collection="discoveries",
        conversations_collection="conversations",
    )
    engine.store = _ExplodingStore()
    engine.keyword_index = _ExplodingKeywordIndex()
    engine.embedder = _ExplodingEmbedder()

    response = engine.search("queue", collections=["documents"], max_results=1)

    assert response.total_results == 0
    assert response.results == []


def test_documents_disabled_project_scan_ignores_markdown_files() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        project_dir = f"{tmp_dir}/project"
        import os

        os.makedirs(project_dir, exist_ok=True)
        with open(f"{project_dir}/README.md", "w", encoding="utf-8") as f:
            f.write("# Readme\n")
        with open(f"{project_dir}/app.py", "w", encoding="utf-8") as f:
            f.write("print('ok')\n")

        engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
        engine.config = KnowledgeForgeConfig(
            data_dir=f"{tmp_dir}/data",
            documents_enabled=False,
            ignore_patterns=[],
            obsidian_extensions=[".md"],
            code_extensions=[".py"],
            project_paths=[{"path": project_dir, "name": "project"}],
        )

        scanned = engine._scan_project_files(project_dir, "project")

        assert scanned["markdown"] == []
        assert scanned["code"] == [f"{project_dir}/app.py"]


def test_git_project_scan_excludes_untracked_and_missing_files(tmp_path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "nested").mkdir()
    (tmp_path / ".cache").mkdir()
    tracked = ("tracked file.py", "nested/tracked.py", "missing.py", ".cache/ignored.py")
    for name in (*tracked, "nested/untracked.py", "untracked.py"):
        (tmp_path / name).write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-f", "--", *tracked], check=True)
    (tmp_path / "missing.py").unlink()

    engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
    engine.config = KnowledgeForgeConfig(
        data_dir=str(tmp_path / "data"),
        documents_enabled=False,
        ignore_patterns=[".cache"],
        code_extensions=[".py"],
    )

    scanned = engine._scan_project_files(str(tmp_path), "project")

    assert set(scanned["code"]) == {
        str(tmp_path / "tracked file.py"),
        str(tmp_path / "nested/tracked.py"),
    }


def test_project_batch_clamps_stale_markdown_progress() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
        engine._scan_project_files = lambda project_path, project_name: {
            "markdown": [],
            "code": [],
        }

        result = engine.ingest_project_batch(
            tmp_dir,
            "project",
            state={
                "phase": "code",
                "markdown_index": 25,
                "code_index": 0,
            },
        )

        assert result["status"] == "done"
        assert result["markdown_index"] == 0
        assert result["markdown_total"] == 0


def test_answer_memory_cards_fallback_considers_all_and_returns_limited_cards() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        registry = MemoryRegistry(f"{tmp_dir}/memory.sqlite3")
        for index, title in enumerate(
            [
                "Workflow queue routing",
                "Epismo retry behavior",
                "Dashboard ingestion status",
            ],
            start=1,
        ):
            registry.upsert_card(
                MemoryCard(
                    type="decision",
                    project="wellnessreachai",
                    title=title,
                    body=f"WellnessReachAI note {index} about workflow and indexing.",
                    status="active_unverified",
                    confidence="medium",
                    source_date=f"2026-06-0{index}",
                    current_truth=index == 1,
                )
            )

        engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
        engine.config = SimpleNamespace(
            memory_answer_scan_limit=10,
            project_paths=[{"path": f"{tmp_dir}/wellnessreachai", "name": "WellnessReachAI"}],
        )
        engine.memory_registry = registry

        answer = engine.answer_memory_cards(
            question="How does the workflow queue index?",
            project="wellnessreachAI",
            max_cards=1,
            use_model=False,
        )

        assert answer.considered_count == 3
        assert answer.returned_count == 1
        assert answer.model_status == "model_disabled"
        assert answer.selected_cards[0].card.project == "wellnessreachai"
        assert answer.findings[0].claim.startswith("Found 3 matching memory cards")
        assert answer.coverage["current_truth_count"] == 1


def test_answer_memory_cards_model_batches_all_cards_before_selecting_limited_cards() -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        registry = MemoryRegistry(f"{tmp_dir}/memory.sqlite3")
        cards = [
            MemoryCard(
                type="finding",
                project="wellnessreachai",
                title=f"Batch candidate {index}",
                body=f"Candidate {index} has workflow evidence.",
                status="active_unverified",
                confidence="medium",
                source_date=f"2026-06-0{index}",
            )
            for index in range(1, 4)
        ]
        for card in cards:
            registry.upsert_card(card)

        engine = KnowledgeForgeEngine.__new__(KnowledgeForgeEngine)
        engine.config = SimpleNamespace(
            memory_answer_provider="custom",
            memory_answer_api_key="test-key",
            memory_answer_api_base="https://example.invalid/v1",
            memory_answer_model="test-model",
            memory_answer_scan_limit=10,
            memory_answer_batch_size=2,
            project_paths=[],
        )
        engine.memory_registry = registry

        calls = []

        def fake_model_call(*, messages, model_config):
            payload = json.loads(messages[1]["content"])
            calls.append(payload)
            if "cards" in payload:
                card_ids = [item["card_id"] for item in payload["cards"]]
                return {
                    "batch_summary": f"Reviewed {len(card_ids)} cards.",
                    "findings": [
                        {
                            "claim": "Batch has workflow evidence.",
                            "confidence": "medium",
                            "supporting_card_ids": card_ids,
                            "conflicting_card_ids": [],
                        }
                    ],
                    "relevant_card_ids": card_ids,
                }
            selected_id = payload["batch_results"][1]["relevant_card_ids"][0]
            return {
                "answer": "All matching cards were reviewed before selecting one.",
                "findings": [
                    {
                        "claim": "The selected card is grounded in the batch review.",
                        "confidence": "high",
                        "supporting_card_ids": [selected_id],
                        "conflicting_card_ids": ["missing-card"],
                    }
                ],
                "selected_card_ids": [selected_id],
            }

        engine._call_memory_answer_model = fake_model_call

        answer = engine.answer_memory_cards(
            question="workflow evidence",
            project="wellnessreachai",
            max_cards=1,
            use_model=True,
        )

        assert answer.considered_count == 3
        assert answer.returned_count == 1
        assert answer.model_status == "model_used"
        assert answer.model_used == "test-model"
        assert len(calls) == 3
        assert [len(call.get("cards", [])) for call in calls[:2]] == [2, 1]
        assert calls[2]["considered_count"] == 3
        assert answer.selected_cards[0].card.card_id == calls[1]["cards"][0]["card_id"]
        assert answer.findings[0].conflicting_card_ids == []
