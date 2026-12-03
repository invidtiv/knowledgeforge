import asyncio
import json

from fastapi.testclient import TestClient
import pytest

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.core.models import MemoryCard, SemanticRecord
from knowledgeforge.interfaces import mcp_server, rest_api


@pytest.fixture
def engine(tmp_path, monkeypatch):
    cfg = KnowledgeForgeConfig(
        data_dir=str(tmp_path), documents_enabled=False,
        project_aliases={"Canonical Alias": "canonical"},
        keyword_only_collections=["discoveries", "facts", "memory_cards", "codebase"],
    )
    engine = KnowledgeForgeEngine(cfg)
    monkeypatch.setattr(engine.embedder, "embed_query", lambda text: [1.0, 0.0])
    monkeypatch.setattr(mcp_server, "_engine", engine)
    monkeypatch.setattr(rest_api, "_engine", engine)
    return engine


def test_mcp_object_and_rest_list_include_complete_discovery(engine):
    content = "needle " + "x" * 1493
    discovery = engine.store_discovery(content, project="Canonical Alias")
    assert discovery.project == "canonical"
    args = {"query": "needle", "project": "CANONICAL ALIAS", "collections": "discoveries"}
    _, payload = asyncio.run(mcp_server.mcp.call_tool("search_knowledge", args))
    assert list(payload) == ["confidence", "note", "results"]
    hit, = payload["results"]
    assert list(hit)[:9] == ["title", "project", "collection", "date", "status",
                              "similarity", "matched_terms", "ref", "truncated"]
    assert hit["title"] and hit["date"]
    assert hit["project"] == "canonical"
    assert hit["ref"] == f"discovery://{discovery.discovery_id}"
    assert hit["text_preview"] == content
    assert hit["truncated"] is False
    context, = asyncio.run(mcp_server.mcp.call_tool("get_knowledge_context", {"file_path": hit["ref"]}))
    assert json.loads(context.text)["content"] == content
    assert engine.get_knowledge_context(hit["ref"], 1, 1)["content"] == content

    with TestClient(rest_api.app) as client:
        response = client.post("/api/v1/search_knowledge", json={**args, "collections": ["discoveries"]})
        response.raise_for_status()
        assert isinstance(response.json(), list)
        assert response.json()[0]["ref"] == hit["ref"]


def test_semantic_and_memory_context_refs(engine):
    content = "semanticneedle " + "y" * 2400
    semantic = engine.store_semantic_record(SemanticRecord(title="Reference", content=content, project="canonical"))
    hit, = engine.search_snippets("semanticneedle", collections=["facts"])
    assert hit.ref == f"semantic://fact/{semantic.record_id}"
    assert len(hit.text_preview) == 2000
    assert hit.truncated
    assert engine.get_knowledge_context(hit.ref, 1, 1)["content"] == content
    card = engine.store_memory_card(MemoryCard(
        title="Card title", project="canonical", body="cardneedle Useful body.",
        why="Evidence source.", source_date="2026-01-02", source_conversation="example",
    ))
    hit, = engine.search_snippets("cardneedle", collections=["memory_cards"])
    assert hit.ref == f"memory://{card.card_id}"
    assert hit.text_preview == "cardneedle Useful body.\nWhy: Evidence source."
    assert hit.date == "2026-01-02"
    assert "cardneedle Useful body." in engine.get_knowledge_context(hit.ref, 1, 1)["content"]
    text = mcp_server.search_memory_cards("cardneedle")
    assert text.count("Project: canonical") == 1
    assert text.count("Title: Card title") == 1


def test_unknown_project_suggests_three_stored_names(engine):
    for name in ("bsclaim", "bschat-archive", "bshome"):
        engine.keyword_index.upsert_chunks("facts", [name], ["reference"], [{"project": name}])
    payload = engine.search_knowledge("retention", project="bschat", collections=["facts"])
    assert payload.results == []
    assert payload.confidence == "low"
    assert all(name in payload.note for name in ("bsclaim", "bschat-archive", "bshome"))
    assert payload.note.startswith("No stored notes match project 'bschat'")


def test_file_ref_opens_the_indexed_line_range(engine, tmp_path):
    path = tmp_path / "source.py"
    path.write_text("first\nneedle\nthird\nfourth\n")
    engine.keyword_index.upsert_chunks("codebase", ["source-1"], ["needle " + "x" * 800],
                                      [{"file_path": str(path), "start_line": 2, "end_line": 3}])
    hit, = engine.search_snippets("needle", collections=["codebase"])
    assert hit.ref == f"{path}:2-3"
    assert hit.file_path == str(path)
    assert len(hit.text_preview) == 700
    assert hit.truncated
    assert engine.get_knowledge_context(hit.ref, 1, 80)["content"] == "needle\nthird\n"


def test_mcp_budget_preserves_highest_ranked_note(engine):
    from knowledgeforge.interfaces.mcp_server import _fit_search_payload

    ids = [f"fact-{n}" for n in range(6)]
    engine.keyword_index.upsert_chunks(
        "facts", ids,
        [f"needle {n} " + "\\" * 1990 for n in range(6)],
        [{"record_id": str(n), "record_type": "fact", "title": f"Long {n}"} for n in range(6)],
    )
    payload = engine.search_knowledge("needle", collections=["facts"])
    top = payload.results[0].text_preview
    assert len(payload.model_dump_json(indent=2)) > 14_000
    fitted = _fit_search_payload(payload)
    assert len(fitted.model_dump_json(indent=2)) <= 14_000
    assert len(fitted.results) == 6
    assert fitted.results[0].text_preview == top
    assert fitted.results[0].truncated is False
    assert fitted.results[-1].truncated is True


def test_synthetic_alias_dry_run_and_migration_keep_stable_ids(tmp_path, monkeypatch):
    cfg = KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False)
    engine = KnowledgeForgeEngine(cfg)
    monkeypatch.setattr(engine.embedder, "embed_query", lambda text: [1.0, 0.0])
    discovery = engine.store_discovery("legacyneedle", project="Former Name")
    card = engine.memory_registry.upsert_card(MemoryCard(
        title="Legacy card", project="Former Name", body="body",
    ))
    cfg.project_aliases = {"Former Name": "canonical"}
    dry = engine.migrate_project_aliases()
    assert dry["registry"] == dry["keyword"] == dry["vectors"]["discoveries"] == 1
    assert engine.memory_registry.get_card(card.card_id).project == "Former Name"
    assert engine.migrate_project_aliases(dry_run=False) == dry
    assert engine.memory_registry.get_card(card.card_id).project == "canonical"
    hit, = engine.search_snippets("legacyneedle", project="FORMER NAME", collections=["discoveries"])
    assert hit.project == "canonical"
    assert hit.ref == f"discovery://{discovery.discovery_id}"
    assert engine.migrate_project_aliases()["keyword"] == 0
    assert engine.migrate_project_aliases()["vectors"]["discoveries"] == 0


def test_synthetic_alias_collision_is_rejected_before_updates(tmp_path):
    cfg = KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False)
    engine = KnowledgeForgeEngine(cfg)
    original = engine.memory_registry.upsert_card(MemoryCard(title="Duplicate", project="Former", body="body"))
    engine.memory_registry.upsert_card(MemoryCard(title="Duplicate", project="canonical", body="body"))
    cfg.project_aliases = {"Former": "canonical"}
    with pytest.raises(ValueError, match="would collide"):
        engine.migrate_project_aliases(dry_run=False)
    assert engine.memory_registry.get_card(original.card_id).project == "Former"
