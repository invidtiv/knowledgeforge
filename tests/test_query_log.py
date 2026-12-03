from datetime import datetime, timedelta, timezone
import logging
import sqlite3

from fastapi.testclient import TestClient
import pytest

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.core.query_log import timestamp
from knowledgeforge.interfaces import rest_api


@pytest.fixture
def engine(tmp_path):
    collections = ["facts", "runbooks", "project_overviews", "memory_cards",
                   "documents", "codebase", "discoveries", "conversations"]
    config = KnowledgeForgeConfig(data_dir=str(tmp_path), keyword_only_collections=collections)
    engine = KnowledgeForgeEngine(config)
    ref = tmp_path / "context.txt"
    ref.write_text("query telemetry example\n")
    engine.keyword_index.upsert_chunks(
        "facts", ["fact-1"], ["query telemetry example"],
        [{"file_path": str(ref), "title": "Telemetry", "project": "test", "trust_level": "T1"}],
    )
    return engine


def test_log_records_results_and_context_followups(engine):
    results = engine.search_snippets("telemetry", collections=["facts"], surface="mcp-stdio")
    engine.get_knowledge_context(results[0].file_path, 1, 1, surface="mcp-stdio")
    event, = engine.query_log.events()
    assert event["surface"] == "mcp-stdio"
    assert event["tool"] == "search_knowledge"
    assert event["n_candidates"] == event["n_returned"] == 1
    assert event["embed_ms"] == 0
    assert event["errors_json"] == []
    hit, = event["results_json"]
    assert hit == {"rank": 1, "collection": "facts", "chunk_id": "fact-1", "project": "test",
                   "title": "Telemetry", "ref": results[0].file_path,
                   "file_path": results[0].file_path, "score": results[0].score,
                   "cosine": None, "bm25": pytest.approx(-1e-6), "kw_rank": 0}
    assert engine.query_log.stats(7)["context_followup_rate"] == 1
    assert engine.query_log.path.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(engine.query_log.path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_log_captures_independent_leg_failures(engine, monkeypatch):
    engine.config.keyword_only_collections = []
    monkeypatch.setattr(engine.embedder, "embed_query", lambda query: [1.0, 0.0])

    def fail_vector(**kwargs):
        raise RuntimeError("vector store failed")

    def fail_keyword(*args, **kwargs):
        raise sqlite3.OperationalError("keyword store failed")

    monkeypatch.setattr(engine.store, "query", fail_vector)
    monkeypatch.setattr(engine.keyword_index, "search_global", fail_keyword)
    assert not engine.search("telemetry", collections=["facts", "runbooks"]).results
    row, = engine.query_log.events()
    assert row["embed_ms"] > 0
    assert row["latency_ms"] >= row["embed_ms"]
    assert row["errors_json"] == [
        {"collection": "facts", "leg": "vector", "type": "RuntimeError"},
        {"collection": "runbooks", "leg": "vector", "type": "RuntimeError"},
        {"collections": ["facts", "runbooks"], "leg": "keyword", "type": "OperationalError"},
    ]
    assert engine.query_log.stats(7)["errors_by_collection"] == {"facts": 2, "runbooks": 2}


def test_read_only_log_fails_open_with_one_warning(engine, caplog):
    engine.search("telemetry", collections=["facts"])
    engine.query_log.path.chmod(0o400)
    try:
        with caplog.at_level(logging.WARNING):
            assert engine.search("telemetry", collections=["facts"]).results
        assert [r.message for r in caplog.records if "Query log append failed" in r.message] == [
            "Query log append failed: query log is read-only"
        ]
        assert len(engine.query_log.events()) == 1
    finally:
        engine.query_log.path.chmod(0o600)


def test_prune_removes_expired_search_and_context_rows(engine):
    query_log = engine.query_log
    result = engine.search("telemetry", collections=["facts"]).results[0]
    engine.get_knowledge_context(result.metadata["file_path"], 1, 1)
    now = datetime.now(timezone.utc)
    old = timestamp(now - timedelta(days=181))
    with sqlite3.connect(query_log.path) as db:
        db.execute("UPDATE search_events SET ts = ?", (old,))
        db.execute("UPDATE context_fetches SET ts = ?", (old,))
    engine.search("telemetry", collections=["facts"])
    assert query_log.prune(180, now=now) == 2
    assert len(query_log.events()) == 1
    with sqlite3.connect(query_log.path) as db:
        assert db.execute("SELECT COUNT(*) FROM context_fetches").fetchone() == (0,)


def test_queries_endpoint_checks_loopback_and_proxy(engine, monkeypatch):
    monkeypatch.setattr(rest_api, "_engine", engine)
    with TestClient(rest_api.app, client=("127.0.0.1", 12345)) as client:
        response = client.post("/api/v1/search", json={"query": "telemetry", "collections": ["facts"]})
        assert response.status_code == 200
        events = client.get("/api/v1/queries?limit=1&since=2020-01-01").json()
        event, = events
        assert event["surface"] == "rest"
        assert event["results_json"][0]["chunk_id"] == "fact-1"
        assert client.get("/api/v1/queries", headers={"X-KnowledgeForge-Proxy": "gateway"}).status_code == 404
        assert client.get("/api/v1/queries?limit=0").status_code == 422
    with TestClient(rest_api.app, client=("192.0.2.1", 12345)) as client:
        assert client.get("/api/v1/queries").status_code == 404


def test_conversation_search_logs_vector_result(engine, monkeypatch):
    monkeypatch.setattr(engine.embedder, "embed_query", lambda query: [1.0, 0.0])
    monkeypatch.setattr(engine.store, "query", lambda **kwargs: {
        "ids": [["conversation-1"]], "documents": [["Conversation body"]],
        "metadatas": [[{"project": "test", "title": "Conversation"}]], "distances": [[0.2]],
    })
    result = engine.search_conversations("telemetry", project="test", surface="mcp-http")
    assert len(result.results) == 1
    row, = engine.query_log.events()
    assert row["tool"] == "search_conversations"
    assert row["surface"] == "mcp-http"
    assert row["collections"] == ["conversations"]
    hit, = row["results_json"]
    assert hit["chunk_id"] == "conversation-1"
    assert hit["cosine"] == 0.8
    assert hit["score"] == 0.9
    assert hit["bm25"] is None


def test_query_log_redacts_recognizable_credential_patterns(engine):
    fake_key = "sk-" + "x" * 24
    engine.search(f"telemetry {fake_key}", tags=[fake_key], collections=["facts"])
    row, = engine.query_log.events()
    assert row["query"] == "telemetry [REDACTED:openai_key]"
    assert row["args_json"]["tags"] == ["[REDACTED:openai_key]"]


def test_filtered_vector_failure_retries_without_project_and_logs_fallback(engine, monkeypatch):
    engine.config.keyword_only_collections = []
    monkeypatch.setattr(engine.embedder, "embed_query", lambda query: [1.0, 0.0])
    calls = []

    def query(**kwargs):
        calls.append(kwargs)
        if kwargs["where"] != {"status": "active"}:
            raise RuntimeError("filtered vector query failed")
        return {
            "ids": [["outside", "inside"]],
            "documents": [["outside telemetry", "inside telemetry"]],
            "metadatas": [[{"project": "other"}, {"project": "Test", "trust_level": "T1"}]],
            "distances": [[0.05, 0.1]],
        }

    monkeypatch.setattr(engine.store, "query", query)
    response = engine.search("telemetry", collections=["facts"], project="test", max_results=3)
    assert [r.chunk_id for r in response.results if r.similarity is not None] == ["inside"]
    assert calls[0]["where"] == {"$and": [{"project_norm": "test"}, {"status": "active"}]}
    assert calls[1]["n_results"] == 100
    event, = engine.query_log.events()
    assert event["errors_json"] == [
        {"collection": "facts", "leg": "vector", "type": "RuntimeError", "fallback": "unfiltered"},
    ]
    assert engine.query_log.stats(7)["vector_fallbacks_by_collection"] == {"facts": 1}


@pytest.mark.parametrize("failure", ["transport", "server"])
def test_query_embedding_retries_once_then_keeps_vector_results(engine, monkeypatch, failure):
    import httpx

    engine.config.keyword_only_collections = []
    calls = []
    request = httpx.Request("POST", "https://example.invalid/embeddings")
    response = httpx.Response(503, request=request)
    transient = (httpx.RemoteProtocolError("disconnected") if failure == "transport"
                 else httpx.HTTPStatusError("unavailable", request=request, response=response))

    def embed(query):
        calls.append(query)
        if len(calls) == 1:
            raise transient
        return [1.0, 0.0]

    monkeypatch.setattr(engine.embedder, "embed_query", embed)
    monkeypatch.setattr(engine.store, "query", lambda **kw: {
        "ids": [["fact-1"]],
        "documents": [["query telemetry example"]],
        "metadatas": [[{"project": "test", "trust_level": "T1"}]],
        "distances": [[0.1]],
    })
    result = engine.search_knowledge("telemetry", collections=["facts"])
    assert calls == ["telemetry", "telemetry"]
    assert result.results[0].similarity == 0.9 and not result.note
    event, = engine.query_log.events()
    assert event["errors_json"] == [{"leg": "embedding", "type": type(transient).__name__, "retry": True}]
    assert engine.query_log.stats(7)["keyword_only_responses"] == 0


def test_query_embedding_failure_returns_keyword_envelope_at_low_confidence(engine, monkeypatch):
    import httpx

    engine.config.keyword_only_collections = []
    calls = []

    def embed(query):
        calls.append(query)
        raise httpx.RemoteProtocolError("disconnected")

    def unexpected_vector(**kwargs):
        pytest.fail("No vector request may run after embedding failure")

    monkeypatch.setattr(engine.embedder, "embed_query", embed)
    monkeypatch.setattr(engine.store, "query", unexpected_vector)
    monkeypatch.setattr(rest_api, "_engine", engine)

    with TestClient(rest_api.app, client=("127.0.0.1", 12345)) as client:
        response = client.post("/api/v1/search_knowledge/envelope", json={
            "query": "telemetry", "collections": ["facts"],
        })
        response.raise_for_status()
        result = response.json()
    assert result["confidence"] == "low"
    assert "Vector search was unavailable" in result["note"]
    assert len(result["results"]) == 1 and result["results"][0]["similarity"] is None
    assert calls == ["telemetry", "telemetry"]
    event, = engine.query_log.events()
    assert event["errors_json"][-1] == {
        "leg": "embedding", "type": "RemoteProtocolError", "fallback": "keyword_only",
    }
    assert engine.query_log.stats(7)["keyword_only_responses"] == 1


def test_conversation_keyword_fallback_respects_filters(engine, monkeypatch):
    import httpx

    def embed(query):
        raise httpx.ConnectError("disconnected")

    monkeypatch.setattr(engine.embedder, "embed_query", embed)
    engine.keyword_index.upsert_chunks(
        "conversations", ["outside", "inside", "wrong-agent"],
        ["needle before", "needle inside", "needle agent"],
        [
            {"project": "test", "timestamp": "2026-01-01", "source_agent": "codex"},
            {"project": "test", "timestamp": "2026-02-01", "source_agent": "codex"},
            {"project": "test", "timestamp": "2026-02-01", "source_agent": "claude"},
        ],
    )
    result = engine.search_conversations("needle inside", project="test", source_agent="codex",
                                         after="2026-01-15", before="2026-03-01")
    assert result.confidence == "low"
    assert "Vector search was unavailable" in result.note
    assert [row.chunk_id for row in result.results] == ["inside"]
    assert engine.query_log.stats(7)["keyword_only_responses"] == 1
