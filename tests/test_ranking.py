from knowledgeforge.core.ranking import RankingParameters, fuse


def test_repairs_a_weak_singleton_keyword_match():
    params = RankingParameters("remote-play TURN coturn relay", 60, 0.55, 0.45, 0.45, {"coturn": 3.0, "turn": 1.0}, 4.0, 0.55)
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
    params = RankingParameters("coturn relay", 60, 0.55, 0.45, 0.45, {"coturn": 3.0, "turn": 1.0}, 4.0, 0.55)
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


def test_common_overlap_does_not_rescue_weak_hit(tmp_path):
    from knowledgeforge.core.keyword_index import KeywordIndex

    index = KeywordIndex(str(tmp_path / "keyword.sqlite3"))
    ids = [str(n) for n in range(20)]
    index.upsert_chunks("facts", ids, ["route tables"] * 20, [{}] * 20)
    index.upsert_chunks("discoveries", ["rare"], ["coturn nginx"], [{}])
    weights, query_idf = index.informative_term_weights({"coturn", "nginx", "route", "tables"}, 0.02)
    assert weights.keys() == {"coturn", "nginx"}
    assert query_idf > sum(weights.values())
    capped, _ = index.informative_term_weights({"coturn", "route"}, 1.0, max_df_count=5)
    assert capped.keys() == {"coturn"}
    params = RankingParameters("coturn nginx route tables", 60, 0.45, 0.55, 0.5, weights, query_idf, 0.55)
    common = {"collection": "facts", "chunk_id": "0", "content": "route tables",
              "trust": 1.0, "bm25": -2.0}
    rare = {"collection": "discoveries", "chunk_id": "rare", "content": "coturn nginx",
            "trust": 1.0, "bm25": -1.0}
    hit, = fuse([], [common, rare], params)
    assert hit["chunk_id"] == "rare"


def test_min_score_applies_to_fusion_rank_not_cosine(tmp_path, monkeypatch):
    from knowledgeforge.config import KnowledgeForgeConfig
    from knowledgeforge.core.engine import KnowledgeForgeEngine

    cfg = KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False)
    engine = KnowledgeForgeEngine(cfg)
    monkeypatch.setattr(engine.embedder, "embed_query", lambda query: [1.0, 0.0])
    meta = {"status": "active", "trust_level": "T1"}
    name = cfg.facts_collection
    engine.store.add(name, ["vect"], ["Similarity evidence"], [[1.0, 0.0]], [meta])
    engine.keyword_index.upsert_chunks(name, ["keyword"], ["coturn"], [meta])
    response = engine.search("coturn", collections=[name], min_score_threshold=0.5)
    hit, = response.results
    assert hit.content == "coturn"
    assert hit.score == 0.55
    assert hit.similarity is None
    assert not engine.search("coturn", collections=[name], min_score=0.56).results


def test_identical_content_across_files_collapses(tmp_path):
    from knowledgeforge.config import KnowledgeForgeConfig
    from knowledgeforge.core.engine import KnowledgeForgeEngine

    cfg = KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False,
                               keyword_only_collections=["facts", "runbooks"])
    engine = KnowledgeForgeEngine(cfg)
    engine.keyword_index.upsert_chunks("facts", ["1"], ["coturn RELAY"], [{"file_path": "/one"}])
    engine.keyword_index.upsert_chunks("runbooks", ["2"], ["coturn   relay"], [{"file_path": "/two"}])
    hit, = engine.search("coturn relay", collections=["facts", "runbooks"]).results
    assert hit.metadata["file_path"] == "/one"


def test_lexical_share_uses_the_full_query_mass():
    from knowledgeforge.core.ranking import informative_share

    assert informative_share(["rare"], {"rare": 2.0}, 5.0) == 0.4
