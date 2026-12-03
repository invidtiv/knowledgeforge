from knowledgeforge.core.ranking import RankingParameters, fuse


def test_repairs_a_weak_singleton_keyword_match():
    params = RankingParameters("remote-play TURN coturn relay", 60, 0.55, 0.45, 0.45, 2)
    relevant = {"collection": "discoveries", "chunk_id": "turn", "content": "remote-play coturn TURN relay",
                "cosine": 0.73, "trust": 0.85}
    singleton = {"collection": "facts", "chunk_id": "weak", "content": "LinkedIn relay example",
                 "cosine": 0.31, "trust": 1.0}
    ranked = fuse([relevant, singleton], [{**singleton, "bm25": -2}, {**relevant, "bm25": -1}], params)
    hit, = ranked
    assert hit["chunk_id"] == "turn"
    assert hit["matched_terms"] == ["coturn", "play", "relay", "remote", "turn"]
    assert 0 < hit["score"] <= 1


def test_drops_candidate_with_no_relevance():
    params = RankingParameters("coturn relay", 60, 0.55, 0.45, 0.45, 2)
    assert not fuse([{"collection": "facts", "chunk_id": "unrelated", "content": "Unrelated",
                      "cosine": 0.2, "trust": 1.0}], [], params)


def test_vector_project_filter_after_metadata_backfill(tmp_path, monkeypatch):
    from knowledgeforge.config import KnowledgeForgeConfig
    from knowledgeforge.core.engine import KnowledgeForgeEngine

    engine = KnowledgeForgeEngine(KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False))
    monkeypatch.setattr(engine.embedder, "embed_query", lambda query: [1.0, 0.0])
    name = engine.config.code_collection
    raw = engine.store.client.get_or_create_collection(name, metadata={"hnsw:space": "cosine"})
    raw.add(ids=["target"], documents=["Unique deployment symbol"], embeddings=[[1.0, 0.0]],
            metadatas=[{"project_name": "MiXeD", "status": "active", "file_path": "/repo/app.py"}])
    engine.store.add(name, ["other"], ["Unique deployment symbol"], [[1.0, 0.0]],
                     [{"project_name": "other", "status": "active", "file_path": "/other/app.py"}])
    assert engine.store.normalize_project_metadata(name, dry_run=True) == 1
    assert engine.store.normalize_project_metadata(name, dry_run=False) == 1
    assert engine.store.normalize_project_metadata(name, dry_run=True) == 0
    hit, = engine.search("Unique deployment symbol", project="mixed", collections=[name]).results
    assert hit.metadata["file_path"] == "/repo/app.py"
    assert hit.similarity == 1.0


def test_engine_reports_low_confidence_for_an_unrelated_query(tmp_path, monkeypatch):
    from knowledgeforge.config import KnowledgeForgeConfig
    from knowledgeforge.core.engine import KnowledgeForgeEngine

    engine = KnowledgeForgeEngine(KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False))
    monkeypatch.setattr(engine.embedder, "embed_query", lambda query: [0.0, 1.0])
    name = engine.config.facts_collection
    engine.store.add(name, ["other"], ["Unrelated example"], [[1.0, 0.0]], [{"status": "active"}])
    response = engine.search("coturn relay", collections=[name])
    assert response.confidence == "low"
    assert not response.results


def test_keyword_ranking_combines_collections_and_preserves_legacy_rows(tmp_path):
    import sqlite3

    from knowledgeforge.core.keyword_index import KeywordIndex

    index = KeywordIndex(str(tmp_path / "keyword.sqlite3"))
    index.upsert_chunks("facts", ["1"], ["relay anecdote"], [{"project": "Elsewhere"}])
    index.upsert_chunks("discoveries", ["2"], ["coturn relay instructions"], [{"project": "MiXeD"}])
    with sqlite3.connect(index.db_path) as db:
        db.execute("UPDATE keyword_chunks SET metadata_json = 'legacy' WHERE chunk_id = '2'")
    filters = {"facts": {"status": "active"}, "discoveries": {"status": "active"}}
    hit, = index.search_global("coturn relay", filters, 10, project="mixed")
    assert hit["chunk_id"] == "2"
    assert hit["metadata"] == {}
