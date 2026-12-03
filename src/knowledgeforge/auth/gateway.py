"""KnowledgeForge Authentication Gateway — FastAPI reverse proxy and A2A facade.

Sits in front of the MCP server (upstream on 127.0.0.1:8743).
Also routes REST API paths to the local REST API (upstream on 127.0.0.1:8742).
Local connections bypass auth. Remote connections require a Telegram-approved
JWT bearer token with a short TTL.

Run directly: python -m knowledgeforge.auth.gateway
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .a2a import (
    A2AAgentProfile,
    A2ATaskRequest,
    agent_id_from_legacy_task_body,
    build_agent_card,
    build_agent_directory_card,
    build_agent_profiles,
    run_knowledge_task,
    task_request_from_legacy_task_body,
    task_request_from_jsonrpc_params,
    to_jsonrpc_task,
)
from .config import AuthGatewayConfig
from .models import Session
from .session_store import SessionStore
from .station_oauth import StationOAuthError, StationOAuthValidator
from .telegram_bot import TelegramAuthBot
from . import token_manager as tm

logger = logging.getLogger(__name__)

# ── Globals (initialized in lifespan) ──────────────────────

config: AuthGatewayConfig
store: SessionStore
bot: TelegramAuthBot | None = None
_upstream_client: httpx.AsyncClient
_api_upstream_client: httpx.AsyncClient
_cleanup_task: asyncio.Task | None = None
_bot_task: asyncio.Task | None = None
station_oauth_validator: StationOAuthValidator | None = None


# ── Lifespan ───────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    global config, store, bot, _upstream_client, _api_upstream_client, _cleanup_task, _bot_task
    global station_oauth_validator

    _suppress_httpx_token_logging()

    config = AuthGatewayConfig()
    config.ensure_jwt_secret().load_telegram_token()

    # Session store
    store = SessionStore(
        db_path=config.db_path_expanded,
        jwt_secret=config.jwt_secret,
        jwt_algorithm=config.jwt_algorithm,
        session_ttl=config.session_ttl_seconds,
    )
    await store.open()

    # Upstream HTTP client (long timeout for SSE)
    _upstream_client = httpx.AsyncClient(
        base_url=config.upstream_url,
        timeout=httpx.Timeout(connect=10, read=None, write=30, pool=10),
    )
    _api_upstream_client = httpx.AsyncClient(
        base_url=config.api_upstream_url,
        timeout=httpx.Timeout(connect=10, read=60, write=30, pool=10),
    )

    if config.station_oauth_enabled:
        station_oauth_validator = StationOAuthValidator(
            issuer_url=config.station_oauth_issuer_url,
            jwks_url=config.station_oauth_jwks_url,
            audience=config.station_oauth_audience,
            required_scope=config.station_oauth_required_scope,
            allowlist_file=config.station_oauth_allowlist_file_expanded,
            jwks_cache_seconds=config.station_oauth_jwks_cache_seconds,
            clock_leeway_seconds=config.station_oauth_clock_leeway_seconds,
        )
        logger.info("Fixed-station OAuth enabled for the MCP endpoint")
    else:
        station_oauth_validator = None

    # Telegram bot (only if token provided)
    if config.telegram_bot_token:
        bot = TelegramAuthBot(
            bot_token=config.telegram_bot_token,
            owner_chat_id=config.telegram_owner_chat_id,
            session_store=store,
            session_ttl_seconds=config.session_ttl_seconds,
        )
        _bot_task = asyncio.create_task(bot.start_polling())
        logger.info("Telegram auth bot started")
    else:
        logger.warning(
            "No KNOWLEDGEFORGE_AUTH_TELEGRAM_BOT_TOKEN set — "
            "remote auth will deny all requests (no approval channel)"
        )

    # Periodic cleanup
    _cleanup_task = asyncio.create_task(_cleanup_loop())

    logger.info(
        "Auth gateway started on %s:%d → MCP %s, REST API %s",
        config.gateway_host, config.gateway_port, config.upstream_url,
        config.api_upstream_url,
    )

    yield

    # Shutdown
    if _cleanup_task:
        _cleanup_task.cancel()
    if _bot_task:
        _bot_task.cancel()
    if bot:
        await bot.stop()
    if station_oauth_validator:
        await station_oauth_validator.close()
    await _upstream_client.aclose()
    await _api_upstream_client.aclose()
    await store.close()
    logger.info("Auth gateway stopped")


app = FastAPI(title="KnowledgeForge Auth Gateway", lifespan=lifespan)


# ── GPT wrapper models ─────────────────────────────────────

class GPTMemoryCardsStartRequest(BaseModel):
    """Request body for starting a GPT memorycards approval flow."""

    query: str = Field(..., min_length=1, max_length=2000)
    project: str | None = Field(default=None, max_length=120)
    topic: str | None = Field(default=None, max_length=500)
    max_results: int = Field(default=6, ge=1, le=10)
    min_score_threshold: float = Field(default=0.35, ge=0.0, le=1.0)


class GPTMemoryCardsQueryRequest(GPTMemoryCardsStartRequest):
    """Request body for completing a GPT memorycards query after approval."""

    request_id: str = Field(..., min_length=1, max_length=64)


# ── Helpers ─────────────────────────────────────────────────

def _get_client_ip(request: Request) -> str:
    """Extract real client IP from trusted reverse-proxy headers.

    Forwarding headers are trusted only when the socket peer is loopback.
    Direct tailnet clients cannot use caller-controlled headers to impersonate
    a local connection.
    """
    peer_ip = _get_socket_peer_ip(request)
    if peer_ip.startswith("127.") or peer_ip == "::1":
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            return real_ip.strip()
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[-1].strip()
    return peer_ip


def _get_socket_peer_ip(request: Request) -> str:
    """Return the network peer, ignoring caller-controlled proxy headers."""
    return request.client.host if request.client else "unknown"


def _is_local(ip: str, request: Request | None = None) -> bool:
    """Check if an IP is a local/loopback address.

    Tailscale Funnel traffic arrives from 127.0.0.1 but carries the
    ``Tailscale-Funnel: true`` header -- that traffic is public and must
    NOT bypass auth.
    """
    if request and request.headers.get("tailscale-funnel") == "true":
        return False
    return ip in config.local_ips or ip.startswith("127.") or ip == "::1"


def _get_bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _has_valid_x_auth(request: Request) -> bool:
    """Check required X-Auth shared secret for remote access."""
    if not config.x_auth_secret:
        return False
    return request.headers.get("x-auth", "") == config.x_auth_secret


def _can_access_a2a_task(
    task: dict,
    session: Session | None,
    client_ip: str,
    request: Request,
) -> bool:
    """Limit task polling to local callers or the owning remote session/IP."""
    if _is_local(client_ip, request):
        return True
    if session and task.get("session_id") == session.id:
        return True
    return bool(not task.get("session_id") and task.get("client_ip") == client_ip)


def _a2a_task_response(task: dict) -> JSONResponse:
    """Serialize a persisted A2A task."""
    if task.get("response"):
        return JSONResponse(task["response"])
    return JSONResponse(
        {
            "id": task["id"],
            "status": {
                "state": task.get("status", "working"),
                "timestamp": task.get("updated_at") or time.time(),
            },
        }
    )


def _agent_profiles() -> dict[str, A2AAgentProfile]:
    """Return the currently configured isolated A2A agent profiles."""
    return build_agent_profiles(
        documents_collections=config.a2a_documents_collections,
        memory_cards_collections=config.a2a_memory_cards_collections,
        conversations_collections=config.a2a_conversations_collections,
        openbrain_collections=config.a2a_openbrain_collections,
    )


def _get_agent_profile(agent_id: str) -> A2AAgentProfile | None:
    return _agent_profiles().get(agent_id)


def _storage_task_id(agent: A2AAgentProfile, task_id: str) -> str:
    """Namespace persisted tasks by agent while preserving public task ids."""
    return f"{agent.id}:{task_id}"


def _gpt_memorycards_query_text(query: str, topic: str | None = None) -> str:
    """Build the memorycards query text from GPT wrapper fields."""
    cleaned_query = query.strip()
    cleaned_topic = (topic or "").strip()
    if cleaned_topic and cleaned_topic.casefold() not in cleaned_query.casefold():
        return f"{cleaned_query}\nTopic: {cleaned_topic}"[:2000]
    return cleaned_query[:2000]


def _is_jsonrpc_request(body: object) -> bool:
    return isinstance(body, dict) and body.get("jsonrpc") == "2.0" and "method" in body


def _jsonrpc_success(request_id: object, result: dict) -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result,
        }
    )


def _jsonrpc_error(
    request_id: object,
    code: int,
    message: str,
    data: dict | None = None,
    *,
    status_code: int = 200,
) -> JSONResponse:
    error: dict[str, object] = {
        "code": code,
        "message": message,
    }
    if data is not None:
        error["data"] = data
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": error,
        },
        status_code=status_code,
    )


async def _authorize_or_challenge(
    request: Request,
    path: str,
    required_scope: str | None = None,
) -> tuple[Session | None, Response | None]:
    """Authorize a request or return a Telegram-approval challenge response."""
    client_ip = _get_client_ip(request)

    if _is_local(client_ip, request):
        return None, None

    try:
        if await store.is_ip_terminated(client_ip):
            logger.warning("Blocked terminated IP %s for /%s", client_ip, path)
            return None, JSONResponse(
                {
                    "error": "terminated",
                    "message": "Connection terminated by operator.",
                },
                status_code=403,
            )
    except Exception:
        logger.exception("Error checking terminated IP %s", client_ip)

    token = _get_bearer_token(request)
    if token:
        session = await store.validate_token(token)
        if not session:
            return None, JSONResponse(
                {
                    "error": "invalid_token",
                    "message": "Token is invalid, expired, or revoked. Request a new connection.",
                },
                status_code=401,
            )

        claims = tm.validate_token(token, config.jwt_secret, config.jwt_algorithm)
        if claims and claims.get("ip") != client_ip:
            await store._audit(
                "ip_mismatch",
                session_id=session.id,
                client_ip=client_ip,
                detail=f"token_ip={claims.get('ip')}",
            )
            logger.warning("IP mismatch: token for %s used from %s", claims.get("ip"), client_ip)
            return None, JSONResponse(
                {
                    "error": "ip_mismatch",
                    "message": "Token was issued for a different IP address.",
                },
                status_code=403,
            )

        scopes = set(str((claims or {}).get("scope") or "").split())
        if required_scope and required_scope not in scopes:
            await store._audit(
                "scope_denied",
                session_id=session.id,
                client_ip=client_ip,
                detail=f"required={required_scope} scopes={','.join(sorted(scopes))}",
            )
            return None, JSONResponse(
                {"error": "scope_denied", "message": "Token scope is not allowed here."},
                status_code=403,
            )

        return session, None

    if config.legacy_x_auth_bypass_enabled and _has_valid_x_auth(request):
        await _track_legacy_x_auth_connection(request, path)
        return None, None

    return None, await _approval_challenge(request, path)


async def _approval_challenge(request: Request, path: str) -> JSONResponse:
    """Create or return a pending Telegram approval request."""
    client_ip = _get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    requested_path = f"/{path}"

    existing = await store.get_pending_for_ip_and_path(client_ip, requested_path)
    if existing:
        request_id = existing["request_id"]
        return JSONResponse(
            {
                "error": "approval_required",
                "message": "Approval is pending in Telegram.",
                "request_id": request_id,
                "status_url": f"/auth/status/{request_id}",
                "token_ttl_seconds": config.session_ttl_seconds,
            },
            status_code=401,
        )

    pending_count = await store.pending_count_for_ip(client_ip)
    if pending_count >= config.max_pending_requests:
        await store._audit(
            "approval_rate_limited",
            client_ip=client_ip,
            detail=f"path=/{path} reason=max_pending",
        )
        return JSONResponse(
            {"error": "rate_limited", "message": "Too many pending approval requests."},
            status_code=429,
        )

    if await store.recent_request_from_ip(client_ip, config.request_cooldown_seconds):
        await store._audit(
            "approval_rate_limited",
            client_ip=client_ip,
            detail=f"path=/{path} reason=cooldown",
        )
        return JSONResponse(
            {"error": "rate_limited", "message": "Please wait before requesting another token."},
            status_code=429,
        )

    if not bot:
        await store._audit(
            "approval_channel_unavailable",
            client_ip=client_ip,
            detail=f"path=/{path}",
        )
        return JSONResponse(
            {
                "error": "approval_channel_unavailable",
                "message": "Telegram approval bot is not configured.",
            },
            status_code=503,
        )

    session = await store.create_pending(client_ip, user_agent, requested_path)
    message_id = await bot.send_approval_request(session)
    if not message_id:
        await store._audit(
            "approval_notification_failed",
            session_id=session.id,
            request_id=session.request_id,
            client_ip=client_ip,
            detail=f"path=/{path}",
        )
        return JSONResponse(
            {
                "error": "approval_notification_failed",
                "message": "Could not send Telegram approval request.",
            },
            status_code=503,
        )

    return JSONResponse(
        {
            "error": "approval_required",
            "message": "Telegram approval request sent. Poll status_url for the bearer token.",
            "request_id": session.request_id,
            "status_url": f"/auth/status/{session.request_id}",
            "token_ttl_seconds": config.session_ttl_seconds,
        },
        status_code=401,
    )


async def _track_legacy_x_auth_connection(request: Request, path: str) -> None:
    """Record legacy X-Auth direct access when explicitly enabled."""
    client_ip = _get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")
    logger.info("Legacy X-Auth bypass for %s on /%s", client_ip, path)
    try:
        conn_id, is_new = await store.track_x_auth_connection(client_ip, user_agent)
        if is_new and bot:
            try:
                msg_id = await bot.send_connection_alert(
                    conn_id, client_ip, user_agent, request.url.path
                )
                if msg_id:
                    await store.set_x_auth_telegram_message_id(conn_id, msg_id)
            except Exception:
                logger.exception("Failed to send X-Auth connection alert")
    except Exception:
        logger.exception("Failed to track X-Auth connection from %s", client_ip)


# ── Auth endpoints (not proxied) ────────────────────────────

async def _auth_status_payload(request_id: str) -> tuple[dict, int]:
    """Return auth status and consume the transient token on first approved poll."""
    session = await store.get_by_request_id(request_id)
    if not session:
        return {"status": "unknown", "message": "No such request"}, 404

    if session.status == "approved" and session.token_hash:
        # Re-derive token?  No — the token was generated at approval time.
        # The client must have been polling and gotten it on the first approved response.
        # We return the token from the approval event (stored transiently).
        # Since we can't re-derive the JWT from its hash, we need to cache it briefly.
        # Implementation: the token is returned via _pending_tokens dict.
        token = _pending_tokens.pop(session.request_id, None)
        if token:
            return {
                "status": "approved",
                "token": token,
                "expires_at": session.expires_at,
                "message": "Connection approved. Use this token as Bearer auth.",
            }, 200
        # Token already collected
        return {
            "status": "approved",
            "message": "Token already issued. If lost, request a new connection.",
            "expires_at": session.expires_at,
        }, 200

    if session.status == "denied":
        return {"status": "denied", "message": "Connection denied by owner."}, 403

    if session.status == "expired":
        return {"status": "expired", "message": "Request expired."}, 410

    # Still pending
    return {"status": "pending", "message": "Waiting for owner approval via Telegram."}, 200


@app.get("/auth/status/{request_id}")
async def auth_status(request_id: str):
    """Poll this endpoint after receiving a 401 to check approval status."""
    payload, status_code = await _auth_status_payload(request_id)
    return JSONResponse(payload, status_code=status_code)


@app.get("/auth/health")
async def auth_health():
    """Gateway health check."""
    active = await store.list_active()
    pending = await store.total_pending()
    return {
        "status": "healthy",
        "active_sessions": len(active),
        "pending_requests": pending,
        "telegram_bot": bot is not None,
        "token_ttl_seconds": config.session_ttl_seconds,
        "legacy_x_auth_bypass_enabled": config.legacy_x_auth_bypass_enabled,
        "station_oauth_enabled": config.station_oauth_enabled,
        "station_oauth_allowlist_ready": bool(
            station_oauth_validator and station_oauth_validator.allowlist_ready
        ),
        "station_oauth_station_count": (
            station_oauth_validator.configured_station_count
            if station_oauth_validator
            else 0
        ),
        "a2a_public_base_url": config.public_base_url,
    }


@app.get("/auth/audit")
async def auth_audit(request: Request, limit: int = 20):
    """Recent audit log entries (local access only)."""
    client_ip = _get_client_ip(request)
    if not _is_local(client_ip, request):
        return JSONResponse(
            {"error": "forbidden", "message": "Audit log is local-only."},
            status_code=403,
        )
    entries = await store.recent_audit(limit=min(limit, 100))
    return {"entries": entries, "count": len(entries)}


@app.get("/auth/sessions")
async def auth_sessions(request: Request):
    """List active sessions (local access only)."""
    client_ip = _get_client_ip(request)
    if not _is_local(client_ip, request):
        return JSONResponse(
            {"error": "forbidden", "message": "Sessions list is local-only."},
            status_code=403,
        )
    active = await store.list_active()
    return {
        "sessions": [s.model_dump() for s in active],
        "count": len(active),
    }


# ── GPT Actions wrappers ───────────────────────────────────

@app.post("/gpt/memorycards/start")
async def gpt_memorycards_start(request: Request):
    """Start a GPT-safe memorycards approval flow without exposing tokens."""
    try:
        body = await request.json()
        GPTMemoryCardsStartRequest.model_validate(body)
    except Exception as exc:
        return JSONResponse(
            {"error": "invalid_request", "message": str(exc)},
            status_code=422,
        )

    challenge = await _approval_challenge(request, "a2a/memorycards/tasks")
    try:
        payload = json.loads(challenge.body.decode("utf-8"))
    except Exception:
        payload = {"error": "approval_error", "message": "Could not parse approval response."}

    request_id = payload.get("request_id")
    if challenge.status_code == 401 and request_id:
        return JSONResponse(
            {
                "status": "approval_required",
                "request_id": request_id,
                "message": payload.get("message", "Approval required."),
                "next_endpoint": "/gpt/memorycards/query",
                "token_ttl_seconds": payload.get("token_ttl_seconds", config.session_ttl_seconds),
            }
        )

    return JSONResponse(payload, status_code=challenge.status_code)


@app.post("/gpt/memorycards/query")
async def gpt_memorycards_query(request: Request):
    """Poll approval and run a memorycards task in one server-side token flow."""
    try:
        body = await request.json()
        wrapper_request = GPTMemoryCardsQueryRequest.model_validate(body)
    except Exception as exc:
        return JSONResponse(
            {"error": "invalid_request", "message": str(exc)},
            status_code=422,
        )

    session = await store.get_by_request_id(wrapper_request.request_id)
    if not session:
        return JSONResponse(
            {"status": "unknown", "message": "No such request."},
            status_code=404,
        )
    if session.requested_path != "/a2a/memorycards/tasks":
        return JSONResponse(
            {
                "status": "forbidden",
                "error": "wrong_approval_scope",
                "message": "This request_id was not approved for memorycards.",
            },
            status_code=403,
        )

    status_payload, status_code = await _auth_status_payload(wrapper_request.request_id)
    if status_payload.get("status") == "pending":
        return JSONResponse({"status": "pending"})
    if status_payload.get("status") != "approved":
        return JSONResponse(status_payload, status_code=status_code)

    token = status_payload.get("token")
    if not token:
        return JSONResponse(
            {
                "status": "approved",
                "error": "token_unavailable",
                "message": (
                    "Approval was already consumed. Start a new approval flow "
                    "and call this wrapper instead of /auth/status."
                ),
            },
            status_code=409,
        )

    task_request = A2ATaskRequest(
        query=_gpt_memorycards_query_text(wrapper_request.query, wrapper_request.topic),
        project=wrapper_request.project,
        max_results=wrapper_request.max_results,
        min_score_threshold=wrapper_request.min_score_threshold,
    )
    agent = _get_agent_profile("memorycards")
    if not agent:
        return JSONResponse({"error": "unknown_agent"}, status_code=500)

    await store._audit(
        "gpt_memorycards_token_consumed",
        request_id=session.request_id,
        session_id=session.id,
        client_ip=_get_client_ip(request),
        detail="token consumed by GPT wrapper",
    )
    task_object, task_status = await _execute_and_store_a2a_task(
        agent=agent,
        task_request=task_request,
        session=session,
        request=request,
    )
    return JSONResponse(task_object, status_code=task_status)


@app.get("/.well-known/agent.json")
async def agent_card():
    """Public directory card for A2A discovery."""
    return build_agent_directory_card(
        config.public_base_url,
        config.session_ttl_seconds,
        _agent_profiles(),
    )


@app.get("/.well-known/agents/{agent_id}.json")
async def named_agent_card(agent_id: str):
    """Public Agent Card for one isolated A2A agent."""
    agent = _get_agent_profile(agent_id)
    if not agent:
        return JSONResponse({"error": "unknown_agent"}, status_code=404)
    return build_agent_card(config.public_base_url, config.session_ttl_seconds, agent)


@app.get("/a2a/agents")
async def list_a2a_agents():
    """List isolated A2A agents."""
    profiles = _agent_profiles()
    return {
        "agents": [
            {
                "id": profile.id,
                "name": profile.name,
                "card_url": f"/.well-known/agents/{profile.id}.json",
                "task_url": f"/a2a/{profile.id}/tasks",
                "collections": list(profile.default_collections),
            }
            for profile in profiles.values()
        ]
    }


@app.post("/a2a/tasks")
async def a2a_legacy_task_entrypoint():
    """Reject broad A2A tasks; callers must choose an isolated agent."""
    return JSONResponse(
        {
            "error": "agent_required",
            "message": "Choose an isolated A2A agent endpoint.",
            "agents_url": "/a2a/agents",
        },
        status_code=400,
    )


@app.post("/a2a/task")
async def a2a_single_task_compat(request: Request):
    """Compatibility shim for legacy clients that POST a singular A2A task."""
    try:
        body = await request.json()
    except Exception as exc:
        return JSONResponse(
            {"error": "invalid_task", "message": str(exc)},
            status_code=422,
        )

    if not isinstance(body, dict):
        return JSONResponse(
            {"error": "invalid_task", "message": "Task body must be a JSON object."},
            status_code=422,
        )

    agent = _get_agent_profile(agent_id_from_legacy_task_body(body))
    if not agent:
        return JSONResponse(
            {
                "error": "unknown_agent",
                "message": (
                    "acceptedAgent must be one of: knowledgeforge, memorycards, "
                    "documents, conversations, openbrain."
                ),
                "agents_url": "/a2a/agents",
            },
            status_code=400,
        )

    session, auth_response = await _authorize_or_challenge(
        request,
        f"a2a/{agent.id}/tasks",
        required_scope=f"knowledgeforge:a2a:{agent.id}",
    )
    if auth_response:
        return auth_response

    if _is_jsonrpc_request(body):
        return await _handle_jsonrpc_message_send(
            agent=agent,
            rpc_body=body,
            session=session,
            request=request,
        )

    try:
        task_request = task_request_from_legacy_task_body(body)
    except Exception as exc:
        return JSONResponse(
            {"error": "invalid_task", "message": str(exc)},
            status_code=422,
        )

    task_object, status_code = await _execute_and_store_a2a_task(
        agent=agent,
        task_request=task_request,
        session=session,
        request=request,
    )
    return JSONResponse(task_object, status_code=status_code)


async def _execute_and_store_a2a_task(
    *,
    agent: A2AAgentProfile,
    task_request: A2ATaskRequest,
    session: Session | None,
    request: Request,
) -> tuple[dict[str, object], int]:
    """Run the internal task path used by REST and JSON-RPC surfaces."""
    task_id = task_request.task_id or f"{agent.id}-{uuid.uuid4().hex[:16]}"
    task_request = task_request.model_copy(update={"task_id": task_id})
    storage_task_id = _storage_task_id(agent, task_id)
    client_ip = _get_client_ip(request)
    user_agent = request.headers.get("user-agent", "")

    existing = await store.get_a2a_task(storage_task_id)
    if existing:
        if not _can_access_a2a_task(existing, session, client_ip, request):
            return {"error": "forbidden"}, 403
        if existing.get("response"):
            return existing["response"], 200
        return {
            "id": task_id,
            "agent_id": agent.id,
            "status": {
                "state": existing.get("status", "working"),
                "timestamp": existing.get("updated_at") or time.time(),
            },
        }, 200

    await store.create_a2a_task(
        task_id=storage_task_id,
        session_id=session.id if session else None,
        client_ip=client_ip,
        user_agent=user_agent,
        query=task_request.extracted_query(),
    )

    try:
        task_object, files_accessed, redactions = await run_knowledge_task(
            request=task_request,
            agent=agent,
            api_client=_api_upstream_client,
            max_results=config.a2a_max_results,
            max_result_chars=config.a2a_max_result_chars,
        )
        status = task_object.get("status", {}).get("state", "completed")
        await store.complete_a2a_task(
            task_id=storage_task_id,
            response=task_object,
            files_accessed=files_accessed,
            redactions=redactions,
            status=status,
        )
        return task_object, 200
    except httpx.HTTPError as exc:
        await store.fail_a2a_task(task_id=storage_task_id, error=str(exc))
        return {
            "id": task_id,
            "agent_id": agent.id,
            "status": {"state": "failed", "timestamp": time.time()},
            "error": "knowledgeforge_upstream_error",
        }, 502
    except Exception as exc:
        logger.exception("A2A task failed: %s", task_id)
        await store.fail_a2a_task(task_id=storage_task_id, error=str(exc))
        return {
            "id": task_id,
            "agent_id": agent.id,
            "status": {"state": "failed", "timestamp": time.time()},
            "error": "task_failed",
        }, 500


async def _handle_jsonrpc_message_send(
    *,
    agent: A2AAgentProfile,
    rpc_body: dict,
    session: Session | None,
    request: Request,
) -> JSONResponse:
    """Handle A2A Inspector-compatible JSON-RPC message/send requests."""
    rpc_id = rpc_body.get("id")
    method = rpc_body.get("method")
    if method != "message/send":
        return _jsonrpc_error(
            rpc_id,
            -32601,
            f"Unsupported JSON-RPC method: {method}",
        )

    try:
        task_request = task_request_from_jsonrpc_params(rpc_body.get("params") or {})
    except Exception as exc:
        return _jsonrpc_error(
            rpc_id,
            -32602,
            "Invalid message/send params.",
            {"message": str(exc)},
        )

    task_object, status_code = await _execute_and_store_a2a_task(
        agent=agent,
        task_request=task_request,
        session=session,
        request=request,
    )
    if status_code == 403:
        return _jsonrpc_error(
            rpc_id,
            -32001,
            "Task access forbidden.",
            {"error": task_object.get("error", "forbidden")},
        )
    if status_code == 502:
        return _jsonrpc_error(
            rpc_id,
            -32603,
            "KnowledgeForge upstream error.",
            {"error": task_object.get("error", "knowledgeforge_upstream_error")},
        )
    if status_code >= 500:
        return _jsonrpc_error(
            rpc_id,
            -32603,
            "Task execution failed.",
            {"error": task_object.get("error", "task_failed")},
        )

    return _jsonrpc_success(rpc_id, to_jsonrpc_task(task_object, agent))


@app.post("/a2a/{agent_id}/tasks")
async def a2a_create_task(agent_id: str, request: Request):
    """Create and complete an isolated KnowledgeForge retrieval task.

    Processing is synchronous for now, but the completed task is persisted so
    callers can poll by task_id.
    """
    agent = _get_agent_profile(agent_id)
    if not agent:
        return JSONResponse({"error": "unknown_agent"}, status_code=404)

    session, auth_response = await _authorize_or_challenge(
        request,
        f"a2a/{agent.id}/tasks",
        required_scope=f"knowledgeforge:a2a:{agent.id}",
    )
    if auth_response:
        return auth_response

    try:
        body = await request.json()
    except Exception as exc:
        return JSONResponse(
            {"error": "invalid_task", "message": str(exc)},
            status_code=422,
        )

    if _is_jsonrpc_request(body):
        return await _handle_jsonrpc_message_send(
            agent=agent,
            rpc_body=body,
            session=session,
            request=request,
        )

    try:
        task_request = A2ATaskRequest.model_validate(body)
    except Exception as exc:
        return JSONResponse(
            {"error": "invalid_task", "message": str(exc)},
            status_code=422,
        )

    task_object, status_code = await _execute_and_store_a2a_task(
        agent=agent,
        task_request=task_request,
        session=session,
        request=request,
    )
    return JSONResponse(task_object, status_code=status_code)


@app.get("/a2a/tasks/{task_id}")
async def a2a_legacy_get_task(task_id: str):
    """Reject broad A2A task polling; callers must poll the owning agent."""
    return JSONResponse(
        {
            "error": "agent_required",
            "message": "Poll the isolated agent endpoint that created this task.",
            "agents_url": "/a2a/agents",
        },
        status_code=400,
    )


@app.get("/a2a/{agent_id}/tasks/{task_id}")
async def a2a_get_task(agent_id: str, task_id: str, request: Request):
    """Poll an A2A task by id."""
    agent = _get_agent_profile(agent_id)
    if not agent:
        return JSONResponse({"error": "unknown_agent"}, status_code=404)

    session, auth_response = await _authorize_or_challenge(
        request,
        f"a2a/{agent.id}/tasks/{task_id}",
        required_scope=f"knowledgeforge:a2a:{agent.id}",
    )
    if auth_response:
        return auth_response

    task = await store.get_a2a_task(_storage_task_id(agent, task_id))
    if not task:
        return JSONResponse({"error": "not_found", "message": "No such task."}, status_code=404)
    client_ip = _get_client_ip(request)
    if not _can_access_a2a_task(task, session, client_ip, request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return _a2a_task_response(task)


# ── Token cache for pending approvals ──────────────────────

_pending_tokens: dict[str, str] = {}
"""request_id → JWT token, populated when approval happens, consumed on first poll."""


# Monkey-patch the store's approve to also cache the token
_original_approve = SessionStore.approve


async def _approve_and_cache(self, request_id: str):
    session, token = await _original_approve(self, request_id)
    _pending_tokens[request_id] = token
    # Auto-evict after 5 minutes (client should poll within seconds)
    asyncio.get_event_loop().call_later(300, _pending_tokens.pop, request_id, None)
    return session, token


SessionStore.approve = _approve_and_cache  # type: ignore[assignment]


# ── Catch-all proxy ─────────────────────────────────────────

@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH", "HEAD"])
async def proxy(request: Request, path: str):
    """Proxy all requests to the upstream KnowledgeForge services.

    Local connections pass through without auth. Remote raw proxy access is
    disabled by default; remote callers should use /a2a/{agent_id}/tasks.
    """
    client_ip = _get_client_ip(request)

    # ── OAuth discovery — return 404 so mcp-remote skips OAuth ──
    if path.startswith(".well-known/") or path == "register":
        return JSONResponse({"error": "not_found"}, status_code=404)

    # ── Local bypass ────────────────────────────────────────
    if _is_local(client_ip, request):
        return await _proxy_request(request, path)

    # ── Fixed stations: issuer token + local machine/app/IP allowlist ──
    is_mcp_path = path == "mcp" or path.startswith("mcp/")
    station_token = _get_bearer_token(request)
    if is_mcp_path and station_token and station_oauth_validator:
        peer_ip = _get_socket_peer_ip(request)
        try:
            principal = await station_oauth_validator.validate(station_token, peer_ip)
        except StationOAuthError as exc:
            logger.warning("Fixed-station OAuth denied from %s: %s", peer_ip, exc.reason)
            await store._audit(
                "station_oauth_denied",
                client_ip=peer_ip,
                detail=f"path=/{path} reason={exc.reason}",
            )
            return JSONResponse(
                {
                    "error": "invalid_station_token",
                    "message": "Fixed-station authorization failed.",
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        await store._audit(
            "station_oauth_authorized",
            client_ip=peer_ip,
            detail=(
                f"path=/{path} machine_id={principal.machine_id} "
                f"app_id={principal.app_id}"
            ),
        )
        return await _proxy_request(request, path)

    # ── Remote: raw MCP/REST proxy is disabled by default ────
    if config.legacy_x_auth_bypass_enabled and _has_valid_x_auth(request):
        await _track_legacy_x_auth_connection(request, path)
        return await _proxy_request(request, path)

    await store._audit(
        "remote_proxy_denied",
        client_ip=client_ip,
        detail=f"path=/{path}",
    )
    return JSONResponse(
        {
            "error": "remote_proxy_disabled",
            "message": (
                "Remote raw proxy access is disabled. Use /a2a/{agent_id}/tasks "
                "or the legacy /a2a/task compatibility endpoint."
            ),
        },
        status_code=403,
    )


# ── Proxy implementation ───────────────────────────────────

def _select_upstream(path: str) -> tuple[httpx.AsyncClient, str]:
    """Choose the local upstream service for a gateway path."""
    if path == "health" or path.startswith("api/"):
        return _api_upstream_client, "REST API"
    return _upstream_client, "MCP server"


async def _proxy_request(request: Request, path: str) -> Response:
    """Forward a request to the appropriate upstream service."""
    url = f"/{path}"
    if request.url.query:
        url += f"?{request.url.query}"

    # Build headers (strip auth, hop-by-hop)
    headers = dict(request.headers)
    for h in ("host", "authorization", "connection", "transfer-encoding", "x-auth"):
        headers.pop(h, None)

    headers["x-knowledgeforge-proxy"] = "gateway"

    body = await request.body()

    # Check if this is an SSE request
    accept = request.headers.get("accept", "")
    is_sse = "text/event-stream" in accept

    method = request.method.upper()
    upstream_client, upstream_name = _select_upstream(path)

    if is_sse:
        return await _proxy_sse(method, url, headers, body, upstream_client, upstream_name)

    # Standard request
    try:
        upstream_resp = await upstream_client.request(
            method=method,
            url=url,
            headers=headers,
            content=body,
        )
    except httpx.ConnectError:
        return JSONResponse(
            {
                "error": "upstream_unavailable",
                "message": f"{upstream_name} is not running.",
            },
            status_code=502,
        )

    # Build response, preserving upstream headers
    resp_headers = dict(upstream_resp.headers)
    for h in ("transfer-encoding", "content-encoding", "content-length"):
        resp_headers.pop(h, None)

    # Explicitly preserve MCP session header for Streamable HTTP clients
    mcp_session_id = upstream_resp.headers.get("Mcp-Session-Id") or upstream_resp.headers.get("mcp-session-id")
    if mcp_session_id:
        resp_headers["Mcp-Session-Id"] = mcp_session_id

    return Response(
        content=upstream_resp.content,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type=upstream_resp.headers.get("content-type"),
    )


async def _proxy_sse(
    method: str,
    url: str,
    headers: dict,
    body: bytes,
    upstream_client: httpx.AsyncClient,
    upstream_name: str,
) -> StreamingResponse:
    """Proxy an SSE (Server-Sent Events) connection with streaming and preserve MCP session headers."""
    try:
        upstream_resp = await upstream_client.send(
            upstream_client.build_request(method=method, url=url, headers=headers, content=body),
            stream=True,
        )
    except httpx.ConnectError:
        return StreamingResponse(
            iter([f"event: error\ndata: {upstream_name} unavailable\n\n".encode()]),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    response_headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    mcp_session_id = upstream_resp.headers.get("Mcp-Session-Id") or upstream_resp.headers.get("mcp-session-id")
    if mcp_session_id:
        response_headers["Mcp-Session-Id"] = mcp_session_id

    async def _stream():
        try:
            async for chunk in upstream_resp.aiter_bytes():
                yield chunk
        except asyncio.CancelledError:
            pass
        finally:
            await upstream_resp.aclose()

    return StreamingResponse(
        _stream(),
        status_code=upstream_resp.status_code,
        media_type=upstream_resp.headers.get("content-type", "text/event-stream"),
        headers=response_headers,
    )


# ── Periodic cleanup ───────────────────────────────────────

async def _cleanup_loop():
    """Expire stale sessions every 60 seconds."""
    while True:
        try:
            await asyncio.sleep(60)
            approved_expired, pending_expired = await store.cleanup_expired()
            total = approved_expired + pending_expired
            if total:
                logger.info(
                    "Cleanup: %d approved expired, %d pending expired",
                    approved_expired, pending_expired,
                )
                # Notify owner via Telegram about expired sessions
                if bot and approved_expired:
                    await bot.notify(
                        f"⏰ *Session Cleanup*\n\n"
                        f"{approved_expired} approved session(s) expired (TTL reached)."
                    )
                if bot and pending_expired:
                    await bot.notify(
                        f"⏰ *Stale Requests Cleaned*\n\n"
                        f"{pending_expired} pending request(s) expired (unanswered >10 min)."
                    )
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("Cleanup error")


# ── Entrypoint ─────────────────────────────────────────────

def _suppress_httpx_token_logging():
    """Suppress httpx INFO logs that leak the bot token in URLs.

    httpx logs every request URL at INFO level, which includes the
    Telegram bot token in ``https://api.telegram.org/bot<TOKEN>/...``.
    We raise httpx's log level to WARNING so tokens stay out of journald.
    """
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main():
    """Run the auth gateway with uvicorn."""
    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    _suppress_httpx_token_logging()

    cfg = AuthGatewayConfig()
    uvicorn.run(
        "knowledgeforge.auth.gateway:app",
        host=cfg.gateway_host,
        port=cfg.gateway_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
