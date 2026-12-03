import asyncio
import json

import pytest
import httpx

from knowledgeforge.auth.gateway import _get_client_ip
from knowledgeforge.auth.a2a import (
    A2ATaskRequest,
    agent_id_from_legacy_task_body,
    build_agent_card,
    build_agent_profiles,
    run_knowledge_task,
    task_request_from_legacy_task_body,
    task_request_from_jsonrpc_params,
    to_jsonrpc_task,
)
from knowledgeforge.auth.sanitizer import SanitizationReport, is_blocked_path, sanitize_text


AGENTS = build_agent_profiles(
    documents_collections=["documents"],
    memory_cards_collections=["memory_cards"],
    conversations_collections=["conversations"],
    openbrain_collections=["openbrain"],
)


class _RequestStub:
    def __init__(self, headers: dict[str, str], host: str = "10.0.0.5") -> None:
        self.headers = headers
        self.client = type("Client", (), {"host": host})()


def test_blocks_secret_paths() -> None:
    assert is_blocked_path("/srv/app/.env")
    assert is_blocked_path("/srv/app/secrets/api-token.txt")
    assert is_blocked_path("/srv/app/config/private/settings.yaml")
    assert is_blocked_path("/srv/app/data/prod.sqlite3")
    assert not is_blocked_path("/srv/app/docs/auth-flow.md")


def test_sanitizes_common_secret_shapes() -> None:
    report = SanitizationReport()
    text = sanitize_text(
        "token sk-proj-abcdefghijklmnopqrstuvwxyz123456 "
        "bot 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi "
        "db postgres://user:pass@example.com:5432/app",
        report,
    )

    assert "sk-proj-" not in text
    assert "123456789:" not in text
    assert "postgres://user:pass" not in text
    assert report.redactions["openai_key"] == 1
    assert report.redactions["telegram_bot_token"] == 1
    assert report.redactions["connection_string"] == 1


def test_client_ip_ignores_forwarding_headers_from_direct_peer() -> None:
    request = _RequestStub(
        {
            "x-forwarded-for": "127.0.0.1, 203.0.113.10",
            "x-real-ip": "203.0.113.10",
        }
    )

    assert _get_client_ip(request) == "10.0.0.5"


def test_client_ip_accepts_real_ip_from_loopback_proxy() -> None:
    request = _RequestStub(
        {
            "x-forwarded-for": "127.0.0.1, 203.0.113.10",
            "x-real-ip": "203.0.113.10",
        },
        host="127.0.0.1",
    )

    assert _get_client_ip(request) == "203.0.113.10"


def test_a2a_task_request_extracts_message_parts() -> None:
    request = A2ATaskRequest(
        message={
            "role": "user",
            "parts": [
                {"type": "text", "text": "Find the auth workflow"},
                {"type": "data", "data": {"ignored": True}},
            ],
        }
    )

    assert request.extracted_query() == "Find the auth workflow"


def test_a2a_task_request_extracts_data_part_query() -> None:
    request = A2ATaskRequest(
        messages=[
            {
                "role": "user",
                "parts": [
                    {
                        "type": "data",
                        "data": {"query": "Find Telegram approval flow"},
                    }
                ],
            }
        ]
    )

    assert request.extracted_query() == "Find Telegram approval flow"


def test_agent_card_has_inspector_required_fields() -> None:
    card = build_agent_card(
        "https://ligthwarriorworld.lol",
        1800,
        AGENTS["documents"],
    )

    assert card["url"] == "https://ligthwarriorworld.lol/a2a/documents/tasks"
    assert card["preferredTransport"] == "JSONRPC"
    assert card["protocolVersion"] == "0.3.0"
    assert card["defaultInputModes"] == ["text/plain", "application/json"]
    assert card["defaultOutputModes"] == ["text/plain", "application/json"]
    assert card["skills"][0]["tags"]
    assert card["securitySchemes"]["telegramBearer"]["scheme"] == "bearer"


def test_jsonrpc_message_send_params_convert_to_task_request() -> None:
    request = task_request_from_jsonrpc_params(
        {
            "message": {
                "role": "user",
                "messageId": "rpc-message-1",
                "parts": [{"kind": "text", "text": "Find onboarding docs"}],
                "metadata": {
                    "project": "KnowledgeForge",
                    "collections": ["documents"],
                    "maxResults": 4,
                },
            },
        }
    )

    assert request.task_id == "rpc-message-1"
    assert request.extracted_query() == "Find onboarding docs"
    assert request.project == "KnowledgeForge"
    assert request.collections == ["documents"]
    assert request.max_results == 4


def test_legacy_single_task_body_maps_to_memorycards_request() -> None:
    body = {
        "id": "proj-count-1779238890",
        "sessionId": "session-1779238890",
        "acceptedAgent": "knowledgeforge",
        "message": {
            "role": "user",
            "parts": [{"type": "text", "text": "How many projects exist?"}],
            "metadata": {
                "project": "KnowledgeForge",
                "maxResults": 3,
            },
        },
    }

    assert agent_id_from_legacy_task_body(body) == "memorycards"

    request = task_request_from_legacy_task_body(body)
    assert request.task_id == "proj-count-1779238890"
    assert request.extracted_query() == "How many projects exist?"
    assert request.project == "KnowledgeForge"
    assert request.max_results == 3


def test_legacy_agent_selection_reads_jsonrpc_metadata() -> None:
    body = {
        "jsonrpc": "2.0",
        "id": "rpc-1",
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "messageId": "rpc-1",
                "metadata": {"acceptedAgent": "conversations"},
                "parts": [{"kind": "text", "text": "Find prior decision"}],
            }
        },
    }

    assert agent_id_from_legacy_task_body(body) == "conversations"


def test_to_jsonrpc_task_outputs_a2a_v03_shape() -> None:
    task = {
        "id": "documents-rpc-message-1",
        "status": {"state": "completed", "timestamp": 1779238890.0},
        "artifacts": [
            {
                "artifact_id": "knowledgeforge-context",
                "name": "KnowledgeForge Context",
                "parts": [
                    {"type": "text", "text": "summary"},
                    {"type": "data", "data": {"result_count": 1}},
                ],
            }
        ],
    }

    rpc_task = to_jsonrpc_task(task, AGENTS["documents"])

    assert rpc_task["kind"] == "task"
    assert rpc_task["id"] == "documents-rpc-message-1"
    assert rpc_task["contextId"] == "documents:documents-rpc-message-1"
    assert rpc_task["status"]["state"] == "completed"
    assert rpc_task["status"]["timestamp"].endswith("Z")
    assert rpc_task["artifacts"][0]["artifactId"] == "knowledgeforge-context"
    assert rpc_task["artifacts"][0]["parts"][0] == {"kind": "text", "text": "summary"}
    assert rpc_task["artifacts"][0]["parts"][1] == {
        "kind": "data",
        "data": {"result_count": 1},
    }


def test_a2a_task_filters_and_redacts_results() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/search"
        payload = {
            "query": "auth",
            "total_results": 2,
            "search_time_ms": 12,
            "results": [
                {
                    "content": "safe workflow context",
                    "score": 0.9,
                    "collection": "documents",
                    "metadata": {
                        "file_path": "/home/bsdev/docs/auth-flow.md",
                        "start_line": 10,
                        "end_line": 14,
                        "trust_level": "T2",
                    },
                },
                {
                    "content": "OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwxyz123456",
                    "score": 0.8,
                    "collection": "documents",
                    "metadata": {
                        "file_path": "/home/bsdev/app/.env",
                        "start_line": 1,
                        "end_line": 1,
                    },
                },
            ],
        }
        return httpx.Response(200, content=json.dumps(payload).encode())

    async def run() -> tuple[dict, list[str], dict]:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://knowledgeforge.local",
        ) as client:
            return await run_knowledge_task(
                request=A2ATaskRequest(task_id="task-1", query="auth"),
                agent=AGENTS["documents"],
                api_client=client,
                max_results=6,
                max_result_chars=500,
            )

    task, files, report = asyncio.run(run())
    data = task["artifacts"][0]["parts"][1]["data"]

    assert task["status"]["state"] == "completed"
    assert data["result_count"] == 1
    assert data["blocked_result_count"] == 1
    assert files == ["/home/bsdev/docs/auth-flow.md"]
    assert report["blocked_paths"] == ["/home/bsdev/app/.env"]


@pytest.mark.parametrize(
    ("agent_id", "expected_collection"),
    [
        ("documents", "documents"),
        ("memorycards", "memory_cards"),
        ("conversations", "conversations"),
        ("openbrain", "openbrain"),
    ],
)
def test_agent_profiles_search_only_their_own_collection(
    agent_id: str,
    expected_collection: str,
) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        assert body["collections"] == [expected_collection]
        payload = {
            "query": "scope",
            "total_results": 0,
            "search_time_ms": 1,
            "results": [],
        }
        return httpx.Response(200, content=json.dumps(payload).encode())

    async def run() -> dict:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://knowledgeforge.local",
        ) as client:
            task, _files, _report = await run_knowledge_task(
                request=A2ATaskRequest(task_id=f"{agent_id}-scope", query="scope"),
                agent=AGENTS[agent_id],
                api_client=client,
                max_results=6,
                max_result_chars=500,
            )
            return task

    task = asyncio.run(run())
    data = task["artifacts"][0]["parts"][1]["data"]

    assert task["agent_id"] == agent_id
    assert data["collections"] == [expected_collection]


def test_agent_rejects_cross_collection_request_without_searching() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Search should not be called for denied collections")

    async def run() -> dict:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://knowledgeforge.local",
        ) as client:
            task, _files, _report = await run_knowledge_task(
                request=A2ATaskRequest(
                    task_id="conversation-cross-scope",
                    query="auth",
                    collections=["documents"],
                ),
                agent=AGENTS["conversations"],
                api_client=client,
                max_results=6,
                max_result_chars=500,
            )
            return task

    task = asyncio.run(run())
    data = task["artifacts"][0]["parts"][1]["data"]

    assert task["status"]["state"] == "failed"
    assert data["error"] == "collection_not_allowed"
    assert data["agent_id"] == "conversations"
    assert data["allowed_collections"] == ["conversations"]
    assert data["denied_collections"] == ["documents"]
