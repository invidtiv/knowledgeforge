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


def test_mcp_budget_trims_and_drops_code_before_notes(engine):
    from knowledgeforge.interfaces.mcp_server import _fit_search_payload

    engine.keyword_index.upsert_chunks("facts", ["fact"], ["needle note"], [{}])
    engine.keyword_index.upsert_chunks("codebase", ["source"], ["needle " + "x" * 800], [{}])
    payload = engine.search_knowledge("needle")
    note, code = payload.results
    note_only = payload.model_copy(update={"results": [note]})
    note_size = len(note_only.model_dump_json(indent=2))
    original_note = note.model_dump()
    partial_budget = len(payload.model_dump_json(indent=2)) - 50
    fitted = _fit_search_payload(payload.model_copy(deep=True), partial_budget)
    assert fitted.results[0].model_dump() == original_note
    assert fitted.results[1].truncated
    assert len(fitted.results[1].text_preview) < len(code.text_preview)
    fitted = _fit_search_payload(payload, note_size)
    assert [hit.model_dump() for hit in fitted.results] == [original_note]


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


def test_mcp_api_backend_preserves_search_and_context(engine, monkeypatch):
    from knowledgeforge.interfaces.mcp_api_client import KnowledgeForgeAPIClient

    content = "needle " + "x" * 1400
    discovery = engine.store_discovery(content, project="canonical")
    args = {"query": "needle", "project": "canonical", "collections": "discoveries"}
    direct = mcp_server.search_knowledge(**args)

    with TestClient(rest_api.app, client=("127.0.0.1", 12345)) as transport:
        adapter = KnowledgeForgeAPIClient("http://127.0.0.1:8742")
        adapter.close()
        monkeypatch.setattr(adapter, "_client", transport)
        monkeypatch.setattr(mcp_server, "_engine", adapter)
        forwarded = mcp_server.search_knowledge(**args)
        assert forwarded == direct
        assert mcp_server.get_knowledge_context(f"discovery://{discovery.discovery_id}")["content"] == content

        proxy = {"X-KnowledgeForge-Proxy": "gateway", "X-KnowledgeForge-Surface": "mcp-http"}
        rest_args = {**args, "collections": ["discoveries"]}
        assert transport.post("/api/v1/search_knowledge/envelope", json=rest_args, headers=proxy).status_code == 404
        assert transport.get("/api/v1/projects/context", params={"project": "canonical"}, headers=proxy).status_code == 404
        response = transport.post("/api/v1/search_knowledge", json=rest_args, headers=proxy)
        assert isinstance(response.json(), list)
        assert [row["surface"] for row in engine.query_log.events(latest=True)][:2] == ["rest", "mcp-stdio"]


def test_mcp_api_down_and_explicit_engine(monkeypatch, engine):
    import httpx

    from knowledgeforge.interfaces.mcp_api_client import KnowledgeForgeAPIClient

    monkeypatch.setattr(mcp_server, "_engine", None)
    monkeypatch.delenv("KNOWLEDGEFORGE_MCP_BACKEND", raising=False)
    monkeypatch.setenv("KNOWLEDGEFORGE_API_URL", "http://127.0.0.1:18742")
    adapter = mcp_server.get_engine()
    assert isinstance(adapter, KnowledgeForgeAPIClient)
    adapter.close()

    def disconnected(request):
        raise httpx.ConnectError("refused", request=request)

    with httpx.Client(base_url=adapter.base_url, transport=httpx.MockTransport(disconnected)) as client:
        monkeypatch.setattr(adapter, "_client", client)
        with pytest.raises(RuntimeError, match="KnowledgeForge API is not reachable at http://127.0.0.1:18742"):
            mcp_server.search_knowledge("needle")

    monkeypatch.setattr(mcp_server, "_engine", None)
    monkeypatch.setenv("KNOWLEDGEFORGE_MCP_BACKEND", "engine")
    monkeypatch.setattr(KnowledgeForgeConfig, "load_config", lambda: engine.config)
    assert isinstance(mcp_server.get_engine(), KnowledgeForgeEngine)


def test_mcp_api_backend_routes_cover_all_tools(engine, monkeypatch, tmp_path):
    from knowledgeforge.bridges.ob1_bridge import OB1Bridge
    from knowledgeforge.interfaces.mcp_api_client import KnowledgeForgeAPIClient

    monkeypatch.setattr(engine, "_embed_for_ingest", lambda texts: [[1.0, 0.0] for _ in texts])
    monkeypatch.setattr(OB1Bridge, "fetch_ob1_thoughts", lambda *args, **kwargs: [
        {"id": "test", "content": "Synthetic OB1 note"},
    ])
    monkeypatch.setattr(OB1Bridge, "export_discoveries_to_ob1", lambda *args, **kwargs: {
        "synced": 1, "skipped": 0, "failed": 0,
    })
    path = tmp_path / "example.py"
    path.write_text("def needle():\n    return 42\n")
    monkeypatch.chdir(tmp_path)
    bridge_args = {"supabase_url": "https://example.invalid", "supabase_key": "test"}
    cases = {
        "store_discovery": ({"content": "needle discovery", "project": "canonical"}, "Discovery stored"),
        "store_memory_card": (
            {"memory_type": "decision", "title": "needle", "body": "needle result", "project": "canonical"},
            "Memory card stored",
        ),
        "ingest_path": ({"path": path.name}, "Ingestion complete"),
        "search_knowledge": ({"query": "needle"}, None),
        "get_knowledge_context": ({"file_path": f"{path.name}:2-2"}, "return 42"),
        "search_semantic_memory": ({"query": "needle", "record_type": "fact"}, None),
        "list_semantic_memory": ({"record_type": "fact"}, None),
        "search_memory_cards": ({"query": "needle", "memory_type": "decision"}, "needle"),
        "list_memory_cards": ({"memory_type": "decision"}, "needle"),
        "answer_memory_cards": ({"question": "needle", "use_model": False}, None),
        "get_memory_card_audit": ({}, None),
        "get_semantic_audit": ({}, None),
        "suggest_semantic_promotions": ({"limit": 1}, None),
        "generate_project_overview": ({"project": "canonical"}, None),
        "bootstrap_project_semantic_coverage": ({"project": "canonical"}, None),
        "get_project_context": ({"project": "canonical"}, "# Project Context: canonical"),
        "list_projects": ({}, None),
        "get_discoveries": ({"project": "canonical"}, "needle discovery"),
        "search_conversations": ({"query": "needle"}, None),
        "read_conversation": ({"session_id": "missing"}, "not found"),
        "import_ob1_thoughts": (bridge_args, "documents are disabled"),
        "export_discoveries_to_ob1": (bridge_args, "1 synced"),
    }
    assert set(cases) == {tool.name for tool in asyncio.run(mcp_server.mcp.list_tools())}
    with TestClient(rest_api.app, client=("127.0.0.1", 12345)) as transport:
        adapter = KnowledgeForgeAPIClient("http://127.0.0.1:8742")
        adapter.close()
        monkeypatch.setattr(adapter, "_client", transport)
        monkeypatch.setattr(mcp_server, "_engine", adapter)
        for name, (args, expected) in cases.items():
            output = asyncio.run(mcp_server.mcp.call_tool(name, args))
            if expected:
                assert expected in str(output), name


def test_slow_write_leaves_search_and_health_responsive(engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    started = Event()
    original = engine.store_discovery

    def slow_write(**kwargs):
        started.set()
        time.sleep(5)
        return original(**kwargs)

    monkeypatch.setattr(engine, "store_discovery", slow_write)
    with TestClient(rest_api.app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        args = {"query": "needle", "collections": ["discoveries"]}
        before = time.monotonic()
        client.post("/api/v1/search", json=args).raise_for_status()
        normal_search = time.monotonic() - before
        pending = pool.submit(client.post, "/api/v1/discoveries", json={"content": "synthetic note"})
        assert started.wait(2)

        before = time.monotonic()
        health = client.get("/api/v1/health")
        assert time.monotonic() - before < 0.3
        assert health.json()["status"] in {"warming", "ok"}

        before = time.monotonic()
        client.post("/api/v1/search", json=args).raise_for_status()
        assert time.monotonic() - before < normal_search + 0.5
        assert not pending.done()
        pending.result().raise_for_status()


def test_mixed_api_requests_keep_vector_keyword_parity(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    engine = KnowledgeForgeEngine(KnowledgeForgeConfig(data_dir=str(tmp_path), documents_enabled=False))
    monkeypatch.setattr(rest_api, "_engine", engine)
    def embedding(text):
        # Distinct discovery vectors prevent semantic dedup from merging test records.
        index = int(text.split()[-1]) + 1 if text.startswith("needle ") else 0
        return [float(i == index) for i in range(25)]

    monkeypatch.setattr(engine.embedder, "embed_query", embedding)
    monkeypatch.setattr(engine, "_embed_for_ingest", lambda texts: [embedding("") for _ in texts])

    with TestClient(rest_api.app) as client:
        def exercise(i):
            if i % 3 == 0:
                response = client.post("/api/v1/search", json={
                    "query": "needle", "collections": ["discoveries", "memory_cards"],
                })
            elif i % 3 == 1:
                created = client.post("/api/v1/discoveries", json={"content": f"needle {i}"})
                created.raise_for_status()
                response = client.delete(f"/api/v1/discoveries/{created.json()['discovery_id']}")
            else:
                response = client.post("/api/v1/memory-cards", json={
                    "type": "decision", "title": f"needle {i}", "body": "synthetic", "project": "test",
                })
            response.raise_for_status()

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(exercise, range(24)))

        stats = client.get("/api/v1/stats").json()["collection_parity"]
        assert stats["memory_cards"]["keyword_count"] == stats["memory_cards"]["vector_count"] == 8
        assert stats["discoveries"]["keyword_count"] == stats["discoveries"]["vector_count"] == 0
        assert all(not row["errors_json"] for row in engine.query_log.events())


@pytest.mark.parametrize("operation", ["ingest_file", "answer_memory_cards"])
def test_mcp_long_request_timeout_warns_that_work_may_continue(operation, monkeypatch):
    import httpx

    from knowledgeforge.interfaces.mcp_api_client import KnowledgeForgeAPIClient

    def timed_out(request):
        raise httpx.ReadTimeout("test timeout", request=request)

    adapter = KnowledgeForgeAPIClient("http://127.0.0.1:8742")
    adapter.close()
    with httpx.Client(base_url=adapter.base_url, transport=httpx.MockTransport(timed_out)) as client:
        monkeypatch.setattr(adapter, "_client", client)
        with pytest.raises(RuntimeError, match="The operation may still be running"):
            if operation == "ingest_file":
                adapter.ingest_file("example.py")
            else:
                adapter.answer_memory_cards(question="test")


def test_mcp_tool_definitions_match_pre_threading_wire_schema():
    import hashlib

    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert len(tools) == 22
    definitions = [
        tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in tools
    ]
    description = next(tool for tool in definitions if tool["name"] == "search_knowledge")
    code_rule = (
        '    Returns up to `max_results` stored notes, followed by up to two source-code matches; '
        'name `collections` to search code only.\n\n'
    )
    assert code_rule in description["description"]
    description["description"] = description["description"].replace(code_rule, "", 1)
    description["description"] = description["description"].replace(
        "reflects adequate term coverage or a qualifying cosine with an informative\n"
        "    term match. Low reflects limited evidence. Low with no results means the search completed",
        "reflects adequate evidence from one of those signals. Low reflects\n"
        "    limited evidence. Low with no results means the search completed",
    )
    wire = json.dumps(definitions, ensure_ascii=False, separators=(",", ":")).encode()
    # Captured at 87660cf. The code-selection documentation is the intentional delta.
    assert hashlib.sha256(wire).hexdigest() == "fe1a3fd10784264c344dd241ec28863ba24527b2199f9e5da012af8c58fd2d3a"


@pytest.mark.parametrize("backend", ["api", "engine"])
def test_mcp_dispatch_bounds_calls_and_serializes_embedded_engine(engine, monkeypatch, backend):
    from threading import Lock
    import time

    from knowledgeforge.core.models import SearchKnowledgeResponse
    from knowledgeforge.interfaces.mcp_api_client import MCP_API_CONCURRENCY, KnowledgeForgeAPIClient

    client = KnowledgeForgeAPIClient("http://127.0.0.1:8742") if backend == "api" else engine
    active = max_active = 0
    count_lock = Lock()

    def search(**kwargs):
        nonlocal active, max_active
        with count_lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with count_lock:
            active -= 1
        return SearchKnowledgeResponse(confidence="low", note="No matching results were found.", results=[])

    monkeypatch.setattr(client, "search_knowledge", search)
    monkeypatch.setattr(mcp_server, "_engine", client)

    async def dispatch():
        return await asyncio.gather(*(
            mcp_server.mcp.call_tool("search_knowledge", {"query": "needle"}) for _ in range(16)
        ))

    try:
        replies = asyncio.run(dispatch())
    finally:
        if backend == "api":
            client.close()
    assert len(replies) == 16
    if backend == "engine":
        assert max_active == 1
    else:
        assert 1 < max_active <= MCP_API_CONCURRENCY


def test_default_appends_capped_code_after_notes(engine):
    hits = [{"collection": label, "id": index} for index, label in enumerate(
        ["codebase", "discoveries", "codebase", "codebase", "memory_cards", "codebase", "discoveries"]
    )]
    assert [r["id"] for r in engine._select_default_search_hits(hits, 4)] == [1, 4, 6, 0, 2]
    assert [r["id"] for r in engine._select_default_search_hits(hits, 6)] == [1, 4, 6, 0, 2]


def test_search_knowledge_only_caps_implicit_collections(engine, monkeypatch):
    codes = [
        {"collection": "codebase", "chunk_id": f"code{index}", "score": 0.8,
         "content": "needle", "metadata": {"file_path": f"/src/code{index}.py"},
         "matched_terms": ["needle"], "cosine": 0.8}
        for index in range(4)
    ]
    notes = [
        {"collection": "discoveries", "chunk_id": f"note{index}", "score": 0.6,
         "content": "needle", "metadata": {}, "matched_terms": ["needle"], "cosine": 0.7}
        for index in range(4)
    ]

    def search_global(query, filters, limit, **kwargs):
        return [hit for hit in codes + notes if hit["collection"] in filters][:limit]

    monkeypatch.setattr(engine.keyword_index, "search_global", search_global)
    monkeypatch.setattr("knowledgeforge.core.engine.fuse", lambda _, hits, params: hits)
    monkeypatch.setattr(engine, "_collapse_search_hits", lambda hits, _: hits)
    implicit = engine.search_knowledge("needle")
    explicit = engine.search_knowledge("needle", collections=["codebase", "discoveries"])
    assert [row.collection for row in implicit.results] == ["discoveries"] * 4 + ["codebase"] * 2
    assert [row.collection for row in explicit.results] == ["codebase"] * 4 + ["discoveries"] * 2


def test_default_notes_get_the_same_candidates_and_order_as_explicit_notes(engine, monkeypatch):
    cfg = engine.config
    cfg.search_keyword_candidates = 1
    calls = []

    def search_global(query, filters, limit, **kwargs):
        calls.append(set(filters))
        candidates = [
            {"collection": cfg.code_collection, "chunk_id": "code", "content": "needle",
             "metadata": {}},
            {"collection": cfg.discoveries_collection, "chunk_id": "note", "content": "needle",
             "metadata": {}},
        ]
        return [hit for hit in candidates if hit["collection"] in filters][:limit]

    monkeypatch.setattr(engine.keyword_index, "search_global", search_global)
    monkeypatch.setattr("knowledgeforge.core.engine.fuse", lambda _, hits, params: [
        {**hit, "score": 1.0, "matched_terms": ["needle"]} for hit in hits
    ])
    default = engine.search("needle", max_results=1, include_conversations=False)
    notes = next(group for group in calls if cfg.discoveries_collection in group)
    explicit = engine.search("needle", max_results=1, collections=list(notes))
    assert [(hit.collection, hit.chunk_id) for hit in default.results if hit.collection != cfg.code_collection] == [
        (hit.collection, hit.chunk_id) for hit in explicit.results
    ] == [(cfg.discoveries_collection, "note")]
    assert [hit.collection for hit in default.results] == [cfg.discoveries_collection, cfg.code_collection]
    assert default.total_results == len(default.results) == 2
