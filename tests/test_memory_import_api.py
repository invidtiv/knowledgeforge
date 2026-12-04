import json

from fastapi.testclient import TestClient
import pytest
from typer.testing import CliRunner

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.interfaces import cli, rest_api

EXTRACTION = {
    "conversation_summary": {
        "title": "Import through the API", "date": "2026-12-04",
        "projects_detected": ["knowledgeforge"], "summary": "Session summary.",
    },
    "memory_cards": [{
        "type": "decision", "project": "knowledgeforge", "title": "Reports go through the API",
        "body": "The session report imports cards through the running API.",
        "why": "Only the API opens the stores.", "status": "active_verified",
        "confidence": "high", "current_truth": True, "needs_repo_confirmation": False,
        "tags": ["kfreport"],
    }],
}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    cfg = KnowledgeForgeConfig(
        data_dir=str(tmp_path), documents_enabled=False,
        keyword_only_collections=["discoveries", "facts", "memory_cards", "codebase"],
    )
    engine = KnowledgeForgeEngine(cfg)
    monkeypatch.setattr(rest_api, "_engine", engine)
    return engine


def test_import_route_stores_the_cards_of_one_extraction(engine):
    with TestClient(rest_api.app) as client:
        response = client.post("/api/v1/memory-cards/import", json={"extraction": EXTRACTION})
        response.raise_for_status()
        titles = {card["title"] for card in response.json()}
    assert "Reports go through the API" in titles
    assert engine.get_memory_audit()["total_cards"] == len(titles) == 2


def test_cli_import_and_audit_use_the_running_api(engine, tmp_path, monkeypatch):
    path = tmp_path / "report.json"
    path.write_text(json.dumps(EXTRACTION))
    monkeypatch.setattr(cli, "_api_listening", lambda config: True)
    monkeypatch.setattr(cli, "_get_engine", lambda: pytest.fail("the CLI opened the stores"))
    with TestClient(rest_api.app) as client:
        def api_request(config, method, api_path, **kwargs):
            response = client.request(method, f"/api/v1/{api_path}", **kwargs)
            response.raise_for_status()
            return response.json()

        monkeypatch.setattr(cli, "_api_request", api_request)
        result = CliRunner().invoke(cli.app, ["memory", "import-json", str(path), "--no-summary-card"])
        assert result.exit_code == 0, result.output
        assert "Imported 1 memory cards" in result.output
        audit = CliRunner().invoke(cli.app, ["memory", "audit"])
        assert audit.exit_code == 0, audit.output
        assert "Total cards: 1" in audit.output
