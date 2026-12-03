from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from knowledgeforge.auth.station_oauth import StationOAuthError, StationOAuthValidator


ISSUER = "https://issuer.example.test"
AUDIENCE = "authenticated"
SCOPE = "knowledgeforge:mcp"
TAILSCALE_IP = "100.100.10.20"


def _keypair(kid: str = "test-key"):
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_jwk = jwt.algorithms.ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    public_jwk.update({"kid": kid, "alg": "ES256", "use": "sig"})
    return private_key, public_jwk


def _token(
    private_key,
    *,
    kid: str,
    machine_id: uuid.UUID,
    app_id: uuid.UUID,
    scope: str = SCOPE,
    issuer: str = ISSUER,
    expires_offset: int = 600,
    algorithm: str = "ES256",
) -> str:
    now = int(time.time())
    claims = {
        "iss": issuer,
        "sub": f"machine:{machine_id}",
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + expires_offset,
        "jti": str(uuid.uuid4()),
        "role": "authenticated",
        "app_id": str(app_id),
        "machine_id": str(machine_id),
        "scope": scope,
    }
    return jwt.encode(claims, private_key, algorithm=algorithm, headers={"kid": kid})


def _allowlist(path: Path, machine_id: uuid.UUID, app_id: uuid.UUID, **overrides) -> None:
    station = {
        "machine_id": str(machine_id),
        "app_id": str(app_id),
        "tailscale_ips": [TAILSCALE_IP],
        "scopes": [SCOPE],
        "enabled": True,
        "label": "test station",
    }
    station.update(overrides)
    path.write_text(json.dumps({"stations": [station]}), encoding="utf-8")
    path.chmod(0o600)


def _validator(path: Path, jwk: dict[str, object]) -> StationOAuthValidator:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"keys": [jwk]})
    )
    return StationOAuthValidator(
        issuer_url=ISSUER,
        jwks_url="https://issuer.example.test/jwks.json",
        audience=AUDIENCE,
        required_scope=SCOPE,
        allowlist_file=str(path),
        client=httpx.AsyncClient(transport=transport),
    )


def test_valid_station_token_is_bound_to_machine_app_scope_and_ip(tmp_path: Path) -> None:
    async def run() -> None:
        machine_id, app_id = uuid.uuid4(), uuid.uuid4()
        private_key, jwk = _keypair()
        allowlist = tmp_path / "stations.json"
        _allowlist(allowlist, machine_id, app_id)
        validator = _validator(allowlist, jwk)

        principal = await validator.validate(
            _token(private_key, kid="test-key", machine_id=machine_id, app_id=app_id),
            TAILSCALE_IP,
        )

        assert principal.machine_id == machine_id
        assert principal.app_id == app_id
        assert principal.scopes == frozenset({SCOPE})
        assert principal.label == "test station"
        await validator.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"peer_ip": "100.100.10.21"}, "station_not_allowed"),
        ({"token_scope": "other:scope"}, "scope_denied"),
        ({"token_app": uuid.uuid4()}, "station_not_allowed"),
        ({"token_machine": uuid.uuid4()}, "station_not_allowed"),
        ({"allowlist": {"enabled": False}}, "station_not_allowed"),
        ({"expires_offset": -120}, "invalid_access_token"),
        ({"issuer": "https://wrong.example.test"}, "invalid_access_token"),
    ],
)
def test_station_validation_fails_closed(tmp_path: Path, change: dict, reason: str) -> None:
    async def run() -> None:
        machine_id, app_id = uuid.uuid4(), uuid.uuid4()
        private_key, jwk = _keypair()
        allowlist = tmp_path / "stations.json"
        _allowlist(allowlist, machine_id, app_id, **change.get("allowlist", {}))
        validator = _validator(allowlist, jwk)
        token = _token(
            private_key,
            kid="test-key",
            machine_id=change.get("token_machine", machine_id),
            app_id=change.get("token_app", app_id),
            scope=change.get("token_scope", SCOPE),
            issuer=change.get("issuer", ISSUER),
            expires_offset=change.get("expires_offset", 600),
        )

        with pytest.raises(StationOAuthError, match=reason):
            await validator.validate(token, change.get("peer_ip", TAILSCALE_IP))
        await validator.close()

    asyncio.run(run())


def test_missing_or_overpermissive_allowlist_is_rejected(tmp_path: Path) -> None:
    async def run() -> None:
        machine_id, app_id = uuid.uuid4(), uuid.uuid4()
        private_key, jwk = _keypair()
        missing = tmp_path / "missing.json"
        validator = _validator(missing, jwk)
        token = _token(
            private_key,
            kid="test-key",
            machine_id=machine_id,
            app_id=app_id,
        )
        with pytest.raises(StationOAuthError, match="allowlist_unavailable"):
            await validator.validate(token, TAILSCALE_IP)

        _allowlist(missing, machine_id, app_id)
        os.chmod(missing, 0o644)
        with pytest.raises(StationOAuthError, match="allowlist_permissions_unsafe"):
            await validator.validate(token, TAILSCALE_IP)
        await validator.close()

    asyncio.run(run())


def test_unknown_kid_forces_one_jwks_refresh(tmp_path: Path) -> None:
    async def run() -> None:
        machine_id, app_id = uuid.uuid4(), uuid.uuid4()
        private_key, current_jwk = _keypair("rotated-key")
        allowlist = tmp_path / "stations.json"
        _allowlist(allowlist, machine_id, app_id)
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            keys = [] if calls == 1 else [current_jwk]
            return httpx.Response(200, json={"keys": keys})

        validator = StationOAuthValidator(
            issuer_url=ISSUER,
            jwks_url="https://issuer.example.test/jwks.json",
            audience=AUDIENCE,
            required_scope=SCOPE,
            allowlist_file=str(allowlist),
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        await validator.validate(
            _token(
                private_key,
                kid="rotated-key",
                machine_id=machine_id,
                app_id=app_id,
            ),
            TAILSCALE_IP,
        )
        assert calls == 2
        await validator.close()

    asyncio.run(run())
