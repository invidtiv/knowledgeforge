from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx

from knowledgeforge.auth import gateway
from knowledgeforge.auth.models import Session


class _FakeStore:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.created_path = ""
        self.audit_events: list[dict] = []

    async def get_pending_for_ip_and_path(self, client_ip: str, requested_path: str):
        return None

    async def pending_count_for_ip(self, client_ip: str) -> int:
        return 0

    async def recent_request_from_ip(self, client_ip: str, cooldown_seconds: int) -> bool:
        return False

    async def create_pending(self, client_ip: str, user_agent: str, path: str) -> Session:
        self.created_path = path
        session = _session(
            request_id="req-start",
            status="pending",
            client_ip=client_ip,
            user_agent=user_agent,
            requested_path=path,
        )
        self.sessions[session.request_id] = session
        return session

    async def get_by_request_id(self, request_id: str) -> Session | None:
        return self.sessions.get(request_id)

    async def _audit(self, event: str, **kwargs) -> None:
        self.audit_events.append({"event": event, **kwargs})


class _FakeBot:
    async def send_approval_request(self, session: Session) -> int:
        return 123


def _session(
    *,
    request_id: str,
    status: str,
    requested_path: str = "/a2a/memorycards/tasks",
    token_hash: str | None = None,
    client_ip: str = "203.0.113.10",
    user_agent: str = "test-client",
) -> Session:
    return Session(
        id=f"session-{request_id}",
        request_id=request_id,
        client_ip=client_ip,
        user_agent=user_agent,
        requested_path=requested_path,
        status=status,
        token_hash=token_hash,
        created_at=time.time(),
        approved_at=time.time() if status == "approved" else None,
        expires_at=time.time() + 1800 if status == "approved" else None,
    )


def _install_gateway(monkeypatch, store: _FakeStore) -> None:
    monkeypatch.setattr(
        gateway,
        "config",
        SimpleNamespace(
            session_ttl_seconds=1800,
            max_pending_requests=10,
            request_cooldown_seconds=0,
            a2a_documents_collections=["documents"],
            a2a_memory_cards_collections=["memory_cards"],
            a2a_conversations_collections=["conversations"],
            a2a_openbrain_collections=["openbrain"],
            public_base_url="https://ligthwarriorworld.lol",
        ),
        raising=False,
    )
    monkeypatch.setattr(gateway, "store", store, raising=False)
    monkeypatch.setattr(gateway, "bot", _FakeBot(), raising=False)
    gateway._pending_tokens.clear()


def test_gpt_memorycards_start_returns_request_id_without_polling(monkeypatch) -> None:
    async def run() -> None:
        store = _FakeStore()
        _install_gateway(monkeypatch, store)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway.app),
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/gpt/memorycards/start",
                headers={"x-real-ip": "203.0.113.10"},
                json={
                    "query": "Find WellnessReachAI indexing notes",
                    "project": "WellnessReachAI",
                    "topic": "indexing",
                },
            )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "approval_required"
        assert data["request_id"] == "req-start"
        assert data["next_endpoint"] == "/gpt/memorycards/query"
        assert "token" not in data
        assert store.created_path == "/a2a/memorycards/tasks"

    asyncio.run(run())


def test_gpt_memorycards_query_pending_does_not_consume_token(monkeypatch) -> None:
    async def run() -> None:
        store = _FakeStore()
        store.sessions["req-pending"] = _session(request_id="req-pending", status="pending")
        _install_gateway(monkeypatch, store)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway.app),
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/gpt/memorycards/query",
                json={
                    "request_id": "req-pending",
                    "query": "Find indexing notes",
                    "project": "WellnessReachAI",
                },
            )

        assert response.status_code == 200
        assert response.json() == {"status": "pending"}

    asyncio.run(run())


def test_gpt_memorycards_query_consumes_token_and_returns_task_only(monkeypatch) -> None:
    async def run() -> None:
        store = _FakeStore()
        store.sessions["req-approved"] = _session(
            request_id="req-approved",
            status="approved",
            token_hash="hash",
        )
        _install_gateway(monkeypatch, store)
        gateway._pending_tokens["req-approved"] = "secret-bearer-token"
        captured = {}

        async def fake_execute_and_store_a2a_task(*, agent, task_request, session, request):
            captured["agent_id"] = agent.id
            captured["query"] = task_request.query
            captured["project"] = task_request.project
            captured["max_results"] = task_request.max_results
            captured["session_id"] = session.id
            return {
                "id": "memorycards-test-task",
                "agent_id": agent.id,
                "status": {"state": "completed"},
                "artifacts": [],
            }, 200

        monkeypatch.setattr(
            gateway,
            "_execute_and_store_a2a_task",
            fake_execute_and_store_a2a_task,
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway.app),
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/gpt/memorycards/query",
                json={
                    "request_id": "req-approved",
                    "query": "Find indexing notes",
                    "project": "WellnessReachAI",
                    "topic": "workflow",
                    "max_results": 2,
                },
            )

        assert response.status_code == 200
        assert response.json()["id"] == "memorycards-test-task"
        assert "secret-bearer-token" not in response.text
        assert "req-approved" not in gateway._pending_tokens
        assert captured == {
            "agent_id": "memorycards",
            "query": "Find indexing notes\nTopic: workflow",
            "project": "WellnessReachAI",
            "max_results": 2,
            "session_id": "session-req-approved",
        }
        assert store.audit_events[0]["event"] == "gpt_memorycards_token_consumed"

    asyncio.run(run())


def test_gpt_memorycards_query_reports_consumed_token_without_leaking(monkeypatch) -> None:
    async def run() -> None:
        store = _FakeStore()
        store.sessions["req-used"] = _session(
            request_id="req-used",
            status="approved",
            token_hash="hash",
        )
        _install_gateway(monkeypatch, store)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway.app),
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/gpt/memorycards/query",
                json={
                    "request_id": "req-used",
                    "query": "Find indexing notes",
                    "project": "WellnessReachAI",
                },
            )

        assert response.status_code == 409
        data = response.json()
        assert data["error"] == "token_unavailable"
        assert "token" not in data

    asyncio.run(run())


def test_gpt_memorycards_query_rejects_non_memorycards_request_id(monkeypatch) -> None:
    async def run() -> None:
        store = _FakeStore()
        store.sessions["req-docs"] = _session(
            request_id="req-docs",
            status="approved",
            requested_path="/a2a/documents/tasks",
            token_hash="hash",
        )
        _install_gateway(monkeypatch, store)
        gateway._pending_tokens["req-docs"] = "documents-token"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway.app),
            base_url="http://testserver",
        ) as client:
            response = await client.post(
                "/gpt/memorycards/query",
                json={
                    "request_id": "req-docs",
                    "query": "Find indexing notes",
                    "project": "WellnessReachAI",
                },
            )

        assert response.status_code == 403
        assert response.json()["error"] == "wrong_approval_scope"
        assert gateway._pending_tokens["req-docs"] == "documents-token"

    asyncio.run(run())
