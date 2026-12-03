from __future__ import annotations

import asyncio
from types import SimpleNamespace
import uuid

import httpx
from fastapi.responses import JSONResponse

from knowledgeforge.auth import gateway
from knowledgeforge.auth.station_oauth import StationOAuthError, StationPrincipal


class _Store:
    def __init__(self) -> None:
        self.audit_events: list[dict] = []

    async def _audit(self, event: str, **kwargs) -> None:
        self.audit_events.append({"event": event, **kwargs})

    async def track_x_auth_connection(self, client_ip: str, user_agent: str):
        return "connection", False


class _Validator:
    def __init__(self, *, allow: bool = True) -> None:
        self.allow = allow
        self.seen_peer_ip = ""

    async def validate(self, token: str, peer_ip: str) -> StationPrincipal:
        self.seen_peer_ip = peer_ip
        if not self.allow:
            raise StationOAuthError("station_not_allowed")
        machine_id, app_id = uuid.uuid4(), uuid.uuid4()
        return StationPrincipal(
            machine_id=machine_id,
            app_id=app_id,
            scopes=frozenset({"knowledgeforge:mcp"}),
            subject=f"machine:{machine_id}",
            key_id="key",
        )


def _install(monkeypatch, validator: _Validator, store: _Store) -> None:
    monkeypatch.setattr(
        gateway,
        "config",
        SimpleNamespace(
            local_ips=["127.0.0.1", "::1", "localhost"],
            legacy_x_auth_bypass_enabled=True,
            x_auth_secret="legacy-secret",
        ),
        raising=False,
    )
    monkeypatch.setattr(gateway, "store", store, raising=False)
    monkeypatch.setattr(gateway, "bot", None, raising=False)
    monkeypatch.setattr(gateway, "station_oauth_validator", validator, raising=False)

    async def proxy_response(request, path):
        return JSONResponse({"proxied": path})

    monkeypatch.setattr(gateway, "_proxy_request", proxy_response)


def test_station_oauth_only_bypasses_mcp_and_uses_socket_peer(monkeypatch) -> None:
    async def run() -> None:
        validator, store = _Validator(), _Store()
        _install(monkeypatch, validator, store)
        transport = httpx.ASGITransport(
            app=gateway.app,
            client=("100.101.20.30", 4567),
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            allowed = await client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer station-token",
                    "x-real-ip": "127.0.0.1",
                },
            )
            denied_api = await client.get(
                "/api/stats",
                headers={"authorization": "Bearer station-token"},
            )

        assert allowed.status_code == 200
        assert allowed.json() == {"proxied": "mcp"}
        assert validator.seen_peer_ip == "100.101.20.30"
        assert store.audit_events[0]["event"] == "station_oauth_authorized"
        assert denied_api.status_code == 403

    asyncio.run(run())


def test_invalid_station_token_does_not_fall_back_to_legacy_auth(monkeypatch) -> None:
    async def run() -> None:
        validator, store = _Validator(allow=False), _Store()
        _install(monkeypatch, validator, store)
        transport = httpx.ASGITransport(
            app=gateway.app,
            client=("100.101.20.30", 4567),
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/mcp",
                headers={
                    "authorization": "Bearer bad-token",
                    "x-auth": "legacy-secret",
                },
            )

        assert response.status_code == 401
        assert response.json()["error"] == "invalid_station_token"
        assert response.headers["www-authenticate"] == "Bearer"
        assert store.audit_events[0]["event"] == "station_oauth_denied"

    asyncio.run(run())


def test_legacy_x_auth_still_works_without_bearer(monkeypatch) -> None:
    async def run() -> None:
        validator, store = _Validator(), _Store()
        _install(monkeypatch, validator, store)
        transport = httpx.ASGITransport(
            app=gateway.app,
            client=("100.101.20.30", 4567),
        )
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/mcp", headers={"x-auth": "legacy-secret"})

        assert response.status_code == 200
        assert response.json() == {"proxied": "mcp"}

    asyncio.run(run())
