"""Fail-closed OAuth validation for explicitly enrolled fixed stations."""

from __future__ import annotations

import ipaddress
import json
import os
import stat
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import jwt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


class StationOAuthError(Exception):
    """A fixed-station credential could not be authorized."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FixedStation(BaseModel):
    """One machine identity permitted to call the private MCP endpoint."""

    model_config = ConfigDict(extra="forbid")

    machine_id: uuid.UUID
    app_id: uuid.UUID
    tailscale_ips: list[str] = Field(min_length=1)
    scopes: list[str] = Field(default_factory=lambda: ["knowledgeforge:mcp"])
    enabled: bool = True
    label: str = Field(default="", max_length=120)

    @field_validator("tailscale_ips")
    @classmethod
    def validate_tailscale_ips(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        tailnet_ipv4 = ipaddress.ip_network("100.64.0.0/10")
        for value in values:
            address = ipaddress.ip_address(value)
            if not isinstance(address, ipaddress.IPv4Address) or address not in tailnet_ipv4:
                raise ValueError("fixed-station IPs must be Tailscale CGNAT IPv4 addresses")
            normalized.append(str(address))
        if len(set(normalized)) != len(normalized):
            raise ValueError("duplicate Tailscale IP")
        return normalized

    @field_validator("scopes")
    @classmethod
    def validate_scopes(cls, values: list[str]) -> list[str]:
        if not values or any(not value or any(ch.isspace() for ch in value) for value in values):
            raise ValueError("scopes must be non-empty tokens")
        return values


class FixedStationAllowlist(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stations: list[FixedStation] = Field(default_factory=list)


class StationPrincipal(BaseModel):
    machine_id: uuid.UUID
    app_id: uuid.UUID
    scopes: frozenset[str]
    subject: str
    key_id: str
    label: str = ""


class StationOAuthValidator:
    """Verify issuer tokens and bind them to a local Tailscale allowlist."""

    def __init__(
        self,
        *,
        issuer_url: str,
        jwks_url: str,
        audience: str,
        required_scope: str,
        allowlist_file: str,
        jwks_cache_seconds: int = 300,
        clock_leeway_seconds: int = 30,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.issuer_url = issuer_url.rstrip("/")
        self.jwks_url = jwks_url
        self.audience = audience
        self.required_scope = required_scope
        self.allowlist_path = Path(allowlist_file).expanduser()
        self.jwks_cache_seconds = max(30, min(jwks_cache_seconds, 3600))
        self.clock_leeway_seconds = max(0, min(clock_leeway_seconds, 60))
        self._client = client
        self._owns_client = client is None
        self._jwks: dict[str, object] | None = None
        self._jwks_loaded_at = 0.0
        self._allowlist: FixedStationAllowlist | None = None
        self._allowlist_signature: tuple[int, int] | None = None
        self._validate_urls()

    def _validate_urls(self) -> None:
        issuer = urlparse(self.issuer_url)
        if issuer.scheme != "https" or not issuer.netloc or issuer.query or issuer.fragment:
            raise ValueError("station OAuth issuer URL must be HTTPS")

        jwks = urlparse(self.jwks_url)
        is_loopback_http = jwks.scheme == "http" and jwks.hostname in {
            "127.0.0.1",
            "::1",
            "localhost",
        }
        if not (jwks.scheme == "https" or is_loopback_http) or not jwks.netloc:
            raise ValueError("JWKS URL must be HTTPS or loopback HTTP")

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    @property
    def configured_station_count(self) -> int:
        try:
            return len(self._load_allowlist().stations)
        except StationOAuthError:
            return 0

    @property
    def allowlist_ready(self) -> bool:
        try:
            self._load_allowlist()
        except StationOAuthError:
            return False
        return True

    async def validate(self, token: str, peer_ip: str) -> StationPrincipal:
        """Validate an access token and exact socket-peer Tailscale identity."""
        try:
            ip = str(ipaddress.ip_address(peer_ip))
        except ValueError as exc:
            raise StationOAuthError("invalid_peer_ip") from exc

        allowlist = self._load_allowlist()
        header = self._unverified_header(token)
        key_id = header.get("kid")
        if header.get("alg") != "ES256" or not isinstance(key_id, str) or not key_id:
            raise StationOAuthError("invalid_token_header")

        jwk = await self._find_signing_key(key_id)
        try:
            claims = jwt.decode(
                token,
                key=jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(jwk)),
                algorithms=["ES256"],
                issuer=self.issuer_url,
                audience=self.audience,
                leeway=self.clock_leeway_seconds,
                options={
                    "require": ["exp", "iat", "iss", "sub", "aud", "jti"],
                    "verify_signature": True,
                },
            )
        except jwt.PyJWTError as exc:
            raise StationOAuthError("invalid_access_token") from exc

        machine_id = self._claim_uuid(claims, "machine_id")
        app_id = self._claim_uuid(claims, "app_id")
        subject = claims.get("sub")
        scopes = frozenset(str(claims.get("scope") or "").split())
        if claims.get("role") != "authenticated":
            raise StationOAuthError("invalid_role")
        if subject != f"machine:{machine_id}":
            raise StationOAuthError("invalid_subject")
        if self.required_scope not in scopes:
            raise StationOAuthError("scope_denied")

        for station in allowlist.stations:
            if (
                station.enabled
                and station.machine_id == machine_id
                and station.app_id == app_id
                and ip in station.tailscale_ips
                and self.required_scope in station.scopes
                and self.required_scope in scopes
            ):
                return StationPrincipal(
                    machine_id=machine_id,
                    app_id=app_id,
                    scopes=scopes,
                    subject=str(subject),
                    key_id=key_id,
                    label=station.label,
                )
        raise StationOAuthError("station_not_allowed")

    @staticmethod
    def _claim_uuid(claims: dict[str, object], name: str) -> uuid.UUID:
        try:
            return uuid.UUID(str(claims[name]))
        except (KeyError, ValueError, TypeError) as exc:
            raise StationOAuthError(f"invalid_{name}") from exc

    @staticmethod
    def _unverified_header(token: str) -> dict[str, object]:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise StationOAuthError("invalid_token_header") from exc
        if not isinstance(header, dict):
            raise StationOAuthError("invalid_token_header")
        return header

    def _load_allowlist(self) -> FixedStationAllowlist:
        try:
            file_stat = self.allowlist_path.stat()
            if not stat.S_ISREG(file_stat.st_mode):
                raise StationOAuthError("allowlist_not_regular_file")
            if file_stat.st_uid != os.geteuid() or stat.S_IMODE(file_stat.st_mode) & 0o077:
                raise StationOAuthError("allowlist_permissions_unsafe")
            signature = (file_stat.st_mtime_ns, file_stat.st_size)
            if self._allowlist is not None and signature == self._allowlist_signature:
                return self._allowlist
            raw = json.loads(self.allowlist_path.read_text(encoding="utf-8"))
            parsed = FixedStationAllowlist.model_validate(raw)
        except StationOAuthError:
            raise
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            raise StationOAuthError("allowlist_unavailable") from exc

        identities: set[tuple[uuid.UUID, uuid.UUID]] = set()
        for station in parsed.stations:
            identity = (station.machine_id, station.app_id)
            if identity in identities:
                raise StationOAuthError("duplicate_station_identity")
            identities.add(identity)
        self._allowlist = parsed
        self._allowlist_signature = signature
        return parsed

    async def _find_signing_key(self, key_id: str) -> dict[str, object]:
        jwks = await self._get_jwks()
        key = self._key_from_jwks(jwks, key_id)
        if key is None:
            jwks = await self._get_jwks(force=True)
            key = self._key_from_jwks(jwks, key_id)
        if key is None:
            raise StationOAuthError("unknown_signing_key")
        return key

    async def _get_jwks(self, *, force: bool = False) -> dict[str, object]:
        now = time.monotonic()
        if (
            not force
            and self._jwks is not None
            and now - self._jwks_loaded_at < self.jwks_cache_seconds
        ):
            return self._jwks
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(5.0),
                follow_redirects=False,
                trust_env=False,
            )
        try:
            response = await self._client.get(self.jwks_url)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise StationOAuthError("jwks_unavailable") from exc
        if not isinstance(body, dict) or not isinstance(body.get("keys"), list):
            raise StationOAuthError("invalid_jwks")
        self._jwks = body
        self._jwks_loaded_at = now
        return body

    @staticmethod
    def _key_from_jwks(jwks: dict[str, object], key_id: str) -> dict[str, object] | None:
        keys = jwks.get("keys")
        if not isinstance(keys, list):
            return None
        for candidate in keys:
            if (
                isinstance(candidate, dict)
                and candidate.get("kid") == key_id
                and candidate.get("kty") == "EC"
                and candidate.get("crv") == "P-256"
                and candidate.get("alg") in (None, "ES256")
                and candidate.get("use") in (None, "sig")
            ):
                return candidate
        return None
