"""Loopback API client for MCP tools. Only the API opens the stores."""
import re
from pathlib import Path
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter

from knowledgeforge.core.models import (
    Discovery, IngestResult, MemoryCard, MemoryCardAnswer, ProjectInfo,
    SearchKnowledgeResponse, SearchResponse, SemanticRecord,
)


MCP_API_CONCURRENCY = 8


class KnowledgeForgeAPIClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=httpx.Timeout(120, connect=5),
            limits=httpx.Limits(
                max_connections=MCP_API_CONCURRENCY,
                max_keepalive_connections=MCP_API_CONCURRENCY,
            ),
            trust_env=False,
        )

    def close(self):
        self._client.close()

    def _request(self, method, path, *, payload=None, params=None, surface=None, timeout=None):
        headers = {"X-KnowledgeForge-Surface": surface} if surface else None
        options = {"timeout": timeout} if timeout is not None else {}
        try:
            response = self._client.request(
                method, f"/api/v1/{path}", json=payload, params=params, headers=headers, **options
            )
        except httpx.ReadTimeout as exc:
            if path in {"ingest", "memory-cards/answer"}:
                raise RuntimeError(
                    f"KnowledgeForge API timed out waiting for {path}. The operation may still be running."
                ) from exc
            raise RuntimeError(f"KnowledgeForge API timed out waiting for {path}.") from exc
        except httpx.TransportError as exc:
            raise RuntimeError(f"KnowledgeForge API is not reachable at {self.base_url}.") from exc
        if response.status_code == 404 and path == "context":
            raise FileNotFoundError("KnowledgeForge could not find the requested context.")
        if not response.is_success:
            raise RuntimeError(f"KnowledgeForge API returned HTTP {response.status_code} for {path}.")
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError(f"KnowledgeForge API returned an invalid response for {path}.") from exc

    def _list(self, path, model, **params):
        values = {key: value for key, value in params.items() if value is not None}
        return TypeAdapter(list[model]).validate_python(self._request("GET", path, params=values))

    def search_knowledge(self, *, surface, **payload):
        return SearchKnowledgeResponse.model_validate(
            self._request("POST", "search_knowledge/envelope", payload=payload, surface=surface)
        )

    def get_knowledge_context(self, file_path, start_line=1, line_count=80, *, surface):
        # The API has a different working directory from stdio callers.
        if "://" not in file_path:
            ref = re.fullmatch(r"(.*)(:\d+-\d+)", file_path)
            path, lines = ref.groups() if ref else (file_path, "")
            local_path = Path(path).expanduser().absolute()
            if local_path.is_file():
                file_path = f"{local_path}{lines}"
        return self._request("POST", "context", surface=surface, payload={
            "file_path": file_path, "start_line": start_line, "line_count": line_count,
        })

    def store_discovery(self, **payload):
        return Discovery.model_validate(self._request("POST", "discoveries", payload=payload))

    def search_semantic_records(self, *, record_type=None, surface, **payload):
        if record_type:
            payload["collections"] = [record_type]
        return SearchResponse.model_validate(
            self._request("POST", "semantic-records/search", payload=payload, surface=surface)
        )

    def list_semantic_records(self, **params):
        return self._list("semantic-records", SemanticRecord, **params)

    def store_memory_card(self, card):
        return MemoryCard.model_validate(
            self._request("POST", "memory-cards", payload=card.model_dump(mode="json"))
        )

    def search_memory_cards(self, *, memory_type=None, surface, **payload):
        if memory_type:
            payload["collections"] = [memory_type]
        return SearchResponse.model_validate(
            self._request("POST", "memory-cards/search", payload=payload, surface=surface)
        )

    def list_memory_cards(self, *, memory_type=None, **params):
        return self._list("memory-cards", MemoryCard, type=memory_type, **params)

    def answer_memory_cards(self, **payload):
        return MemoryCardAnswer.model_validate(
            self._request("POST", "memory-cards/answer", payload=payload, timeout=300)
        )

    def get_memory_audit(self):
        return self._request("GET", "memory-cards/audit")

    def get_semantic_audit(self):
        return self._request("GET", "semantic-records/audit")

    def suggest_promotions(self, project=None, limit=20):
        return self._request("POST", "semantic-records/suggest-promotions",
                             payload={"project": project or "", "limit": limit})

    def generate_project_overview(self, project, *, surface):
        return SemanticRecord.model_validate(self._request(
            "POST", "semantic-records/generate-overview", payload={"project": project}, surface=surface
        ))

    def bootstrap_project_semantic_coverage(self, project, *, surface):
        return self._request("POST", "semantic-records/bootstrap-project",
                             payload={"project": project}, surface=surface)

    def get_project_context(self, project, *, surface):
        return self._request("GET", "projects/context", params={"project": project}, surface=surface)

    def list_projects(self):
        return self._list("projects", ProjectInfo)

    def ingest_project(self, path, project_name):
        return IngestResult.model_validate(self._request(
            "POST", "ingest", payload={"path": str(Path(path).absolute()), "project_name": project_name}, timeout=600
        ))

    def ingest_file(self, path):
        return IngestResult.model_validate(
            self._request("POST", "ingest", payload={"path": str(Path(path).absolute())}, timeout=300)
        )

    def get_discoveries(self, **params):
        return self._list("discoveries", Discovery, **params)

    def search_conversations(self, *, surface, **payload):
        return SearchResponse.model_validate(
            self._request("POST", "conversations/search", payload=payload, surface=surface)
        )

    def get_conversation(self, session_id, start_line=None, end_line=None):
        params = {name: value for name, value in {"start_line": start_line, "end_line": end_line}.items()
                  if value is not None}
        return self._request("GET", f"conversations/{quote(session_id, safe='')}", params=params)["content"]

    def import_ob1_thoughts(self, **payload):
        return self._request("POST", "bridge/ob1/import", payload=payload, timeout=300)

    def export_discoveries_to_ob1(self, **payload):
        return self._request("POST", "bridge/ob1/export", payload=payload, timeout=300)
