from fastapi.testclient import TestClient
import pytest

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.core.models import SemanticRecord
from knowledgeforge.interfaces import rest_api


@pytest.fixture
def engine(tmp_path, monkeypatch):
    cfg = KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False)
    engine = KnowledgeForgeEngine(cfg)
    monkeypatch.setattr(engine.embedder, "embed_query", lambda text: [1.0, 0.0])
    return engine


def test_discovery_lifecycle_updates_keyword_rows(engine):
    collection = engine.config.discoveries_collection
    note = engine.store_discovery("discoveryunique", context="Initial")
    assert len(engine.keyword_index.search("discoveryunique", collection)) == 1
    duplicate = engine.store_discovery("discoveryunique", context="Additional")
    assert duplicate.discovery_id == note.discovery_id
    hit, = engine.keyword_index.search("discoveryunique", collection)
    assert "Additional" in hit["metadata"]["context"]
    engine.discovery_manager.update(note.discovery_id, {"content": "discoverychanged"})
    assert not engine.keyword_index.search("discoveryunique", collection)
    assert engine.keyword_index.search("discoverychanged", collection)
    engine.confirm_discovery(note.discovery_id)
    hit, = engine.keyword_index.search("discoverychanged", collection, filters={"confirmed": True})
    assert hit["metadata"]["trust_level"] == "T2"
    promoted = engine.promote_discovery_to_semantic(note.discovery_id, "fact")
    hit, = engine.keyword_index.search("discoverychanged", collection)
    assert hit["metadata"]["promoted_semantic_record_id"] == promoted.record_id
    assert engine.keyword_index.search("discoverychanged", engine.config.facts_collection)
    assert engine.reject_discovery(note.discovery_id)
    assert not engine.keyword_index.search("discoverychanged", collection)
    assert not engine.store.collection_ids(collection)


def test_semantic_lifecycle_updates_keyword_rows(engine):
    collection = engine.config.facts_collection
    record = engine.store_semantic_record(SemanticRecord(title="Original", content="factoriginal"))
    replacement, superseded = engine.replace_semantic_record(
        record.record_id, "fact", "Replacement", "factreplacement"
    )
    assert superseded
    engine.config.keyword_only_collections = [collection]
    assert not engine.search("factoriginal", collections=[collection]).results
    assert engine.search("factreplacement", collections=[collection]).results
    assert engine.update_semantic_record_status(replacement.record_id, "fact", "archived")
    assert not engine.search("factreplacement", collections=[collection]).results
    assert engine.store.collection_ids(collection) == engine.keyword_index.collection_ids(collection)


def test_reconcile_repairs_missing_and_orphans_and_health_reports_drift(engine, monkeypatch):
    collection = engine.config.discoveries_collection
    engine.store.add(collection, ["missing"], ["needle"], [[1.0, 0.0]], [{"status": "active"}])
    engine.keyword_index.upsert_chunks(collection, ["orphan"], ["orphan"], [{}])
    monkeypatch.setattr(rest_api, "_engine", engine)
    with TestClient(rest_api.app) as client:
        dry = engine.reconcile_keyword_index(collection, dry_run=True)
        assert dry[collection] == {"missing": 1, "orphans": 1}
        assert engine.keyword_index.collection_ids(collection) == {"orphan"}
        # Counts can match even when IDs differ; the explicit reconcile detects this.
        engine.keyword_index.delete_by_ids(collection, ["orphan"])
        assert client.get("/api/v1/health").json()["status"] == "degraded"
        engine.keyword_index.upsert_chunks(collection, ["orphan"], ["orphan"], [{}])
        assert engine.reconcile_keyword_index(collection) == dry
        assert engine.keyword_index.collection_ids(collection) == {"missing"}
        assert engine.reconcile_keyword_index(collection, dry_run=True)[collection] == {"missing": 0, "orphans": 0}
        assert client.get("/api/v1/health").json()["status"] == "ok"
        parity = client.get("/api/v1/stats").json()["collection_parity"]
        assert parity[collection] == {"vector_count": 1, "keyword_count": 1,
                                      "parity": "ok", "drift_fraction": 0.0}


def test_startup_reconciles_only_small_collections(engine):
    for collection in (engine.config.discoveries_collection, engine.config.code_collection):
        engine.store.add(collection, [f"{collection}-1"], ["needle"], [[1.0, 0.0]], [{"status": "active"}])
    restarted = KnowledgeForgeEngine(engine.config)
    assert restarted.keyword_index.collection_ids(engine.config.discoveries_collection) == {"discoveries-1"}
    assert not restarted.keyword_index.collection_ids(engine.config.code_collection)
