"""A2A-style task facade for KnowledgeForge search."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel, Field, field_validator

from .sanitizer import SanitizationReport, is_blocked_path, sanitize_text, sanitize_value


TASK_STATES = {"submitted", "working", "input-required", "completed", "failed", "canceled"}
DEFAULT_A2A_INPUT_MODES = ["text/plain", "application/json"]
DEFAULT_A2A_OUTPUT_MODES = ["text/plain", "application/json"]
LEGACY_A2A_AGENT_ALIASES = {
    "knowledgeforge": "memorycards",
    "knowledgeforge.memory": "memorycards",
    "knowledgeforge-memory": "memorycards",
    "memory": "memorycards",
    "memories": "memorycards",
    "memorycards": "memorycards",
    "memory-cards": "memorycards",
    "memory_cards": "memorycards",
    "knowledgeforge.documents": "documents",
    "knowledgeforge-documents": "documents",
    "document": "documents",
    "documents": "documents",
    "docs": "documents",
    "conversation": "conversations",
    "conversations": "conversations",
    "chat": "conversations",
    "chats": "conversations",
    "openbrain": "openbrain",
    "open-brain": "openbrain",
    "open_brain": "openbrain",
}


@dataclass(frozen=True)
class A2AAgentProfile:
    """A narrow A2A agent identity and its collection boundary."""

    id: str
    name: str
    description: str
    default_collections: tuple[str, ...]
    allowed_collections: tuple[str, ...]
    skill_id: str
    skill_name: str
    skill_description: str


class A2ATaskRequest(BaseModel):
    """Minimal task request accepted by the KnowledgeForge A2A facade."""

    task_id: str | None = Field(default=None, min_length=1, max_length=128)
    query: str | None = Field(default=None, min_length=1, max_length=2000)
    message: str | dict[str, Any] | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)
    project: str | None = Field(default=None, max_length=120)
    collections: list[str] | None = None
    max_results: int = Field(default=6, ge=1, le=10)
    min_score_threshold: float = Field(default=0.35, ge=0.0, le=1.0)

    @field_validator("task_id")
    @classmethod
    def validate_task_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-")
        if any(char not in allowed for char in value):
            raise ValueError("task_id may only contain letters, digits, underscore, dot, colon, or dash")
        return value

    def extracted_query(self) -> str:
        """Return the requested search text from supported input shapes."""
        if self.query and self.query.strip():
            return self.query.strip()
        message_text = _extract_message_text(self.message)
        if message_text:
            return message_text

        text_parts: list[str] = []
        for message in self.messages:
            message_text = _extract_message_text(message)
            if message_text:
                text_parts.append(message_text)

        return "\n".join(part.strip() for part in text_parts if part.strip())[:2000]


def _extract_message_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()[:2000]
    if not isinstance(value, dict):
        return ""

    text_parts: list[str] = []
    parts = value.get("parts")
    if isinstance(parts, list):
        for part in parts:
            text = _extract_part_text(part)
            if text:
                text_parts.append(text)

    content = value.get("content")
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for part in content:
            text = _extract_part_text(part)
            if text:
                text_parts.append(text)

    return "\n".join(part.strip() for part in text_parts if part.strip())[:2000]


def _extract_part_text(part: Any) -> str:
    if isinstance(part, str):
        return part.strip()
    if not isinstance(part, dict):
        return ""

    kind = part.get("type") or part.get("kind")
    if kind in {"text", "TextPart"} and isinstance(part.get("text"), str):
        return part["text"].strip()
    if kind in {"data", "DataPart"} and isinstance(part.get("data"), dict):
        for key in ("query", "question", "text"):
            value = part["data"].get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def build_agent_profiles(
    *,
    documents_collections: list[str],
    memory_cards_collections: list[str],
    conversations_collections: list[str],
    openbrain_collections: list[str],
) -> dict[str, A2AAgentProfile]:
    """Build the configured A2A agent profiles."""
    return {
        "documents": A2AAgentProfile(
            id="documents",
            name="KnowledgeForge Documents Agent",
            description=(
                "Searches only indexed KnowledgeForge documents. It has no "
                "access to conversations, code, or unrelated collections."
            ),
            default_collections=tuple(documents_collections),
            allowed_collections=tuple(documents_collections),
            skill_id="knowledgeforge.documents.search",
            skill_name="Search Documents",
            skill_description="Find relevant records from the documents collection only.",
        ),
        "memorycards": A2AAgentProfile(
            id="memorycards",
            name="KnowledgeForge Memory Cards Agent",
            description=(
                "Searches only durable KnowledgeForge memory cards. Use this "
                "agent first for project questions: it retrieves decisions, "
                "constraints, API contracts, resolutions, TODOs, file-path notes, "
                "and environment facts, then returns a sanitized project digest."
            ),
            default_collections=tuple(memory_cards_collections),
            allowed_collections=tuple(memory_cards_collections),
            skill_id="knowledgeforge.memory_cards.search",
            skill_name="Search Project Memory Cards",
            skill_description=(
                "Answer project-level questions by finding and compiling relevant "
                "durable memory cards."
            ),
        ),
        "conversations": A2AAgentProfile(
            id="conversations",
            name="KnowledgeForge Conversations Agent",
            description=(
                "Searches only indexed historical conversation memory. It has no "
                "access to documents, code, or unrelated collections."
            ),
            default_collections=tuple(conversations_collections),
            allowed_collections=tuple(conversations_collections),
            skill_id="knowledgeforge.conversations.search",
            skill_name="Search Conversations",
            skill_description="Find relevant records from the conversations collection only.",
        ),
        "openbrain": A2AAgentProfile(
            id="openbrain",
            name="OpenBrain Knowledge Agent",
            description=(
                "Placeholder agent for future OpenBrain knowledge. It is isolated "
                "from documents and conversations."
            ),
            default_collections=tuple(openbrain_collections),
            allowed_collections=tuple(openbrain_collections),
            skill_id="openbrain.search",
            skill_name="Search OpenBrain",
            skill_description="Find relevant OpenBrain records when that collection is populated.",
        ),
    }


def build_agent_directory_card(
    public_base_url: str,
    token_ttl_seconds: int,
    profiles: dict[str, A2AAgentProfile],
) -> dict[str, Any]:
    """Return a discovery document that points callers to the isolated agents."""
    base = public_base_url.rstrip("/")
    return {
        "name": "KnowledgeForge Agent Directory",
        "description": "Directory of isolated KnowledgeForge retrieval agents.",
        "url": f"{base}/a2a/agents",
        "version": "0.1.0",
        "protocol": "a2a",
        "authentication": _auth_metadata(token_ttl_seconds),
        "capabilities": {
            "streaming": False,
            "statefulTasks": True,
            "polling": True,
            "fileAccess": False,
            "rawRepositoryAccess": False,
        },
        "agents": [
            {
                "id": profile.id,
                "name": profile.name,
                "description": profile.description,
                "card_url": f"{base}/.well-known/agents/{profile.id}.json",
                "task_url": f"{base}/a2a/{profile.id}/tasks",
                "collections": list(profile.default_collections),
            }
            for profile in profiles.values()
        ],
    }


def build_agent_card(
    public_base_url: str,
    token_ttl_seconds: int,
    profile: A2AAgentProfile,
) -> dict[str, Any]:
    """Return public Agent Card metadata."""
    base = public_base_url.rstrip("/")
    task_url = f"{base}/a2a/{profile.id}/tasks"
    return {
        "name": profile.name,
        "description": profile.description,
        "url": task_url,
        "version": "0.1.0",
        "protocol": "a2a",
        "protocolVersion": "0.3.0",
        "preferredTransport": "JSONRPC",
        "additionalInterfaces": [
            {
                "transport": "JSONRPC",
                "url": task_url,
            }
        ],
        "authentication": _auth_metadata(token_ttl_seconds),
        "securitySchemes": {
            "telegramBearer": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "JWT",
                "description": (
                    "Telegram-approved bearer JWT. Call the task endpoint without "
                    "Authorization first to create an approval request."
                ),
            }
        },
        "security": [{"telegramBearer": []}],
        "defaultInputModes": DEFAULT_A2A_INPUT_MODES,
        "defaultOutputModes": DEFAULT_A2A_OUTPUT_MODES,
        "supportsAuthenticatedExtendedCard": False,
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": False,
            "statefulTasks": True,
            "polling": True,
            "fileAccess": False,
            "rawRepositoryAccess": False,
            "collections": list(profile.default_collections),
        },
        "skills": [
            {
                "id": profile.skill_id,
                "name": profile.skill_name,
                "description": profile.skill_description,
                "tags": ["knowledgeforge", profile.id, "retrieval"],
                "inputModes": DEFAULT_A2A_INPUT_MODES,
                "outputModes": DEFAULT_A2A_OUTPUT_MODES,
            },
            {
                "id": "knowledgeforge.compile_context",
                "name": "Compile Sanitized Context",
                "description": (
                    "Return filtered snippets, source metadata, and a concise "
                    "sanitized context packet from this agent's collection boundary."
                ),
                "tags": ["knowledgeforge", "context", "sanitized"],
                "inputModes": ["text/plain"],
                "outputModes": DEFAULT_A2A_OUTPUT_MODES,
            },
        ],
    }


def task_request_from_jsonrpc_params(params: dict[str, Any]) -> A2ATaskRequest:
    """Build an internal task request from A2A JSON-RPC message/send params."""
    if not isinstance(params, dict):
        raise ValueError("JSON-RPC params must be an object.")

    message = params.get("message") or params.get("request")
    if not isinstance(message, dict):
        raise ValueError("message/send params must include a message object.")

    merged_metadata: dict[str, Any] = {}
    if isinstance(params.get("metadata"), dict):
        merged_metadata.update(params["metadata"])
    if isinstance(message.get("metadata"), dict):
        merged_metadata.update(message["metadata"])

    task_id = (
        message.get("taskId")
        or message.get("task_id")
        or message.get("messageId")
        or message.get("message_id")
    )
    if task_id is not None:
        task_id = str(task_id)

    project = merged_metadata.get("project")
    if project is not None and not isinstance(project, str):
        project = None

    collections = merged_metadata.get("collections")
    if not isinstance(collections, list) or not all(isinstance(item, str) for item in collections):
        collections = None

    max_results = _metadata_int(merged_metadata, "max_results", "maxResults", default=6)
    min_score_threshold = _metadata_float(
        merged_metadata,
        "min_score_threshold",
        "minScoreThreshold",
        default=0.35,
    )

    return A2ATaskRequest(
        task_id=task_id,
        message=message,
        project=project,
        collections=collections,
        max_results=max_results,
        min_score_threshold=min_score_threshold,
    )


def agent_id_from_legacy_task_body(body: dict[str, Any]) -> str:
    """Resolve a legacy single-task body to one isolated KnowledgeForge agent."""
    accepted_agent = _legacy_metadata_value(
        body,
        "acceptedAgent",
        "accepted_agent",
        "agentId",
        "agent_id",
        "agent",
    )
    if not accepted_agent:
        return "documents"

    normalized = str(accepted_agent).strip().lower()
    return LEGACY_A2A_AGENT_ALIASES.get(normalized, normalized)


def task_request_from_legacy_task_body(body: dict[str, Any]) -> A2ATaskRequest:
    """Build an internal task request from a legacy /a2a/task payload."""
    if not isinstance(body, dict):
        raise ValueError("Legacy A2A task body must be an object.")

    message = body.get("message")
    if not isinstance(message, dict):
        raise ValueError("Legacy A2A task body must include a message object.")

    task_id = body.get("task_id") or body.get("taskId") or body.get("id")
    if task_id is not None:
        task_id = str(task_id)

    project = _legacy_metadata_value(body, "project")
    if project is not None and not isinstance(project, str):
        project = None

    collections = _legacy_metadata_value(body, "collections")
    if not isinstance(collections, list) or not all(isinstance(item, str) for item in collections):
        collections = None

    metadata = _legacy_metadata(body)
    max_results = _metadata_int(metadata, "max_results", "maxResults", default=6)
    min_score_threshold = _metadata_float(
        metadata,
        "min_score_threshold",
        "minScoreThreshold",
        default=0.35,
    )

    return A2ATaskRequest(
        task_id=task_id,
        message=message,
        project=project,
        collections=collections,
        max_results=max_results,
        min_score_threshold=min_score_threshold,
    )


def to_jsonrpc_task(task_object: dict[str, Any], agent: A2AAgentProfile) -> dict[str, Any]:
    """Convert the internal task object to the A2A v0.3 JSON-RPC Task shape."""
    task_id = str(task_object.get("id") or f"{agent.id}-{uuid.uuid4().hex[:16]}")
    status = task_object.get("status") or {}
    state = str(status.get("state") or "completed")
    timestamp = _iso_timestamp(status.get("timestamp"))

    rpc_task: dict[str, Any] = {
        "kind": "task",
        "id": task_id,
        "contextId": str(task_object.get("context_id") or f"{agent.id}:{task_id}"),
        "status": {
            "state": state,
            "timestamp": timestamp,
        },
        "artifacts": [
            _to_jsonrpc_artifact(artifact)
            for artifact in task_object.get("artifacts", [])
            if isinstance(artifact, dict)
        ],
        "metadata": {
            "agentId": agent.id,
            "agentName": agent.name,
        },
    }
    return rpc_task


def _metadata_int(metadata: dict[str, Any], *keys: str, default: int) -> int:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return default


def _metadata_float(metadata: dict[str, Any], *keys: str, default: float) -> float:
    for key in keys:
        value = metadata.get(key)
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    return default


def _legacy_metadata(body: dict[str, Any]) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    if isinstance(body.get("metadata"), dict):
        metadata.update(body["metadata"])
    message = body.get("message")
    if isinstance(message, dict) and isinstance(message.get("metadata"), dict):
        metadata.update(message["metadata"])
    params = body.get("params")
    if isinstance(params, dict):
        if isinstance(params.get("metadata"), dict):
            metadata.update(params["metadata"])
        params_message = params.get("message")
        if isinstance(params_message, dict) and isinstance(params_message.get("metadata"), dict):
            metadata.update(params_message["metadata"])
        for key in (
            "acceptedAgent",
            "accepted_agent",
            "agentId",
            "agent_id",
            "agent",
        ):
            if key in params:
                metadata[key] = params[key]
    for key in (
        "acceptedAgent",
        "accepted_agent",
        "agentId",
        "agent_id",
        "agent",
        "project",
        "collections",
        "max_results",
        "maxResults",
        "min_score_threshold",
        "minScoreThreshold",
    ):
        if key in body:
            metadata[key] = body[key]
    return metadata


def _legacy_metadata_value(body: dict[str, Any], *keys: str) -> Any:
    metadata = _legacy_metadata(body)
    for key in keys:
        value = metadata.get(key)
        if value not in (None, ""):
            return value
    return None


def _iso_timestamp(value: Any) -> str:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, str) and value:
        return value
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _to_jsonrpc_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    return {
        "artifactId": str(artifact.get("artifact_id") or artifact.get("artifactId") or "artifact"),
        "name": artifact.get("name"),
        "parts": [
            _to_jsonrpc_part(part)
            for part in artifact.get("parts", [])
            if isinstance(part, dict)
        ],
    }


def _to_jsonrpc_part(part: dict[str, Any]) -> dict[str, Any]:
    kind = part.get("kind") or part.get("type")
    if kind in {"data", "DataPart"} and isinstance(part.get("data"), dict):
        return {
            "kind": "data",
            "data": part["data"],
        }
    return {
        "kind": "text",
        "text": str(part.get("text") or ""),
    }


async def run_knowledge_task(
    *,
    request: A2ATaskRequest,
    agent: A2AAgentProfile,
    api_client: httpx.AsyncClient,
    max_results: int,
    max_result_chars: int,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Execute a KnowledgeForge search task and return an A2A task object.

    Returns (task_object, files_accessed, sanitization_report).
    """
    task_id = request.task_id or f"kf-{uuid.uuid4().hex[:16]}"
    query = request.extracted_query()
    if not query:
        return _task(
            task_id=task_id,
            agent=agent,
            state="input-required",
            text="A focused KnowledgeForge question is required.",
            data={"error": "missing_query", "agent_id": agent.id},
        ), [], {"blocked_paths": [], "redactions": {}}

    selected_collections, denied_collections = _select_collections(
        requested=request.collections,
        allowed=list(agent.allowed_collections),
        defaults=list(agent.default_collections),
    )
    if denied_collections:
        return _task(
            task_id=task_id,
            agent=agent,
            state="failed",
            text=(
                f"{agent.name} cannot access requested collections: "
                f"{', '.join(denied_collections)}."
            ),
            data={
                "error": "collection_not_allowed",
                "agent_id": agent.id,
                "allowed_collections": list(agent.allowed_collections),
                "denied_collections": denied_collections,
            },
        ), [], {"blocked_paths": [], "redactions": {}}

    if not selected_collections:
        return _task(
            task_id=task_id,
            agent=agent,
            state="completed",
            text=f"{agent.name} has no configured collections yet.",
            data={
                "agent_id": agent.id,
                "query": sanitize_text(query),
                "collections": [],
                "result_count": 0,
                "blocked_result_count": 0,
                "results": [],
            },
        ), [], {"blocked_paths": [], "redactions": {}}

    result_limit = min(request.max_results, max_results)

    response = await api_client.post(
        "/api/v1/search",
        headers={"X-KnowledgeForge-Surface": "a2a"},
        json={
            "query": query,
            "project": request.project,
            "collections": selected_collections,
            "max_results": result_limit,
            "min_score_threshold": request.min_score_threshold,
        },
    )
    response.raise_for_status()
    payload = response.json()

    report = SanitizationReport()
    results: list[dict[str, Any]] = []
    blocked_count = 0
    files_accessed: list[str] = []

    for item in payload.get("results", []):
        collection = str(item.get("collection") or "")
        if collection not in selected_collections:
            continue

        metadata = item.get("metadata") or {}
        file_path = str(metadata.get("file_path") or metadata.get("source_file") or "")
        if is_blocked_path(file_path):
            blocked_count += 1
            report.blocked_paths.append(file_path)
            continue

        text = sanitize_text(str(item.get("content") or "")[:max_result_chars], report)
        safe_meta = sanitize_value(_public_metadata(metadata), report)
        if file_path:
            files_accessed.append(file_path)

        results.append(
            {
                "collection": sanitize_text(str(item.get("collection") or ""), report),
                "score": item.get("score"),
                "source": safe_meta,
                "text": text,
            }
        )

    compiled_text = _compile_text(query, results, blocked_count)
    task_object = _task(
        task_id=task_id,
        agent=agent,
        state="completed",
        text=compiled_text,
        data={
            "agent_id": agent.id,
            "agent_name": agent.name,
            "query": sanitize_text(query, report),
            "project": sanitize_text(request.project or "", report) or None,
            "collections": selected_collections,
            "result_count": len(results),
            "blocked_result_count": blocked_count,
            "results": results,
        },
    )
    return task_object, files_accessed, report.as_dict()


def _select_collections(
    *,
    requested: list[str] | None,
    allowed: list[str],
    defaults: list[str],
) -> tuple[list[str], list[str]]:
    allowed_set = set(allowed)
    if requested:
        denied = [name for name in requested if name not in allowed_set]
        selected = [name for name in requested if name in allowed_set]
        return selected, denied
    return [name for name in defaults if name in allowed_set], []


def _public_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    public_keys = {
        "file_path",
        "source_file",
        "start_line",
        "end_line",
        "chunk_type",
        "trust_level",
        "status",
        "confidence",
        "project",
        "project_name",
        "record_type",
        "title",
        "category",
        "severity",
        "language",
        "heading_path",
        "frontmatter_project",
    }
    return {key: metadata.get(key) for key in public_keys if metadata.get(key) not in (None, "")}


def _compile_text(query: str, results: list[dict[str, Any]], blocked_count: int) -> str:
    lines = [
        "KnowledgeForge context packet",
        f"Question: {query}",
        f"Relevant results: {len(results)}",
    ]
    if blocked_count:
        lines.append(f"Blocked sensitive sources: {blocked_count}")
    if not results:
        lines.append("No relevant sanitized KnowledgeForge records were found.")
        return "\n".join(lines)

    for idx, result in enumerate(results, 1):
        source = result.get("source", {})
        title = source.get("title") or source.get("heading_path") or source.get("file_path") or source.get("source_file") or "KnowledgeForge record"
        location = _format_location(source)
        lines.append("")
        lines.append(f"{idx}. {title} (score {result.get('score')})")
        if location:
            lines.append(f"Source: {location}")
        lines.append(str(result.get("text") or "").strip())
    return "\n".join(lines)


def _format_location(source: dict[str, Any]) -> str:
    path = source.get("file_path") or source.get("source_file") or ""
    start = source.get("start_line")
    end = source.get("end_line")
    if path and start and end:
        return f"{path}:{start}-{end}"
    if path:
        return str(path)
    project = source.get("project") or source.get("project_name") or source.get("frontmatter_project")
    return str(project or "")


def _task(
    task_id: str,
    agent: A2AAgentProfile,
    state: str,
    text: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    if state not in TASK_STATES:
        raise ValueError(f"Unsupported task state: {state}")
    now = time.time()
    return {
        "id": task_id,
        "agent_id": agent.id,
        "status": {
            "state": state,
            "timestamp": now,
        },
        "artifacts": [
            {
                "artifact_id": "knowledgeforge-context",
                "name": "KnowledgeForge Context",
                "parts": [
                    {"type": "text", "text": text},
                    {"type": "data", "data": data},
                ],
            }
        ],
    }


def _auth_metadata(token_ttl_seconds: int) -> dict[str, Any]:
    return {
        "schemes": ["Bearer"],
        "description": (
            "Remote clients first call this agent's task endpoint without a bearer token. "
            "The owner receives a Telegram approval request; once approved, poll "
            "/auth/status/{request_id} and use the returned bearer token. "
            f"Tokens expire after {token_ttl_seconds // 60} minutes and are scoped "
            "to the approved agent."
        ),
    }


def dumps_json(value: Any) -> str:
    """Compact JSON serialization for SQLite."""
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))
