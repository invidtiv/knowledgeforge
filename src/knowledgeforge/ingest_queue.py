"""Deterministic queue-backed project ingestion runner for KnowledgeForge."""

from __future__ import annotations

import json
import logging
import http.client
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine

logger = logging.getLogger(__name__)


def _state_path(config: KnowledgeForgeConfig) -> Path:
    return Path(config.data_dir) / "ingest_queue.json"


def _lock_path(config: KnowledgeForgeConfig) -> Path:
    return Path(config.data_dir) / "ingest_queue.lock"


def _project_defaults(name: str, path: str) -> dict[str, Any]:
    return {
        "name": name,
        "path": path,
        "status": "pending",
        "attempts": 0,
        "last_attempt_at": None,
        "last_success_at": None,
        "last_error": "",
        "phase": "markdown",
        "markdown_index": 0,
        "code_index": 0,
        "markdown_total": 0,
        "code_total": 0,
    }


def load_state(config: KnowledgeForgeConfig, *, persist: bool = True) -> dict[str, Any]:
    path = _state_path(config)
    raw_state: dict[str, Any] = {}
    if path.exists():
        raw_state = json.loads(path.read_text(encoding="utf-8"))

    existing_projects = {
        str(project.get("name")): project
        for project in raw_state.get("projects", [])
        if project.get("name")
    }

    projects: list[dict[str, Any]] = []
    for proj in config.project_paths:
        name = proj.get("name", Path(proj["path"]).name)
        merged = _project_defaults(name, proj["path"])
        merged.update(existing_projects.get(name, {}))
        merged["name"] = name
        merged["path"] = proj["path"]
        projects.append(merged)

    state = {
        "created_at": raw_state.get("created_at", time.time()),
        "updated_at": raw_state.get("updated_at", time.time()),
        "projects": projects,
    }
    if persist and (not path.exists() or raw_state.get("projects") != projects):
        save_state(config, state)
    return state


def _write_json(path: Path, payload: Any) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp_path = Path(handle.name)
        try:
            json.dump(payload, handle, indent=2)
            handle.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def save_state(config: KnowledgeForgeConfig, state: dict[str, Any]) -> None:
    state["updated_at"] = time.time()
    _write_json(_state_path(config), state)


def read_last_chunk_ingest(config: KnowledgeForgeConfig) -> float | None:
    path = Path(config.data_dir) / "last_chunk_ingest.json"
    try:
        return float(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None


def record_chunk_ingest(config: KnowledgeForgeConfig) -> float:
    now = time.time()
    _write_json(Path(config.data_dir) / "last_chunk_ingest.json", now)
    return now


def pick_next_project(state: dict[str, Any]) -> dict[str, Any] | None:
    candidates = [p for p in state["projects"] if p["status"] in {"running", "pending", "retry"}]
    if not candidates:
        return None
    priority = {"running": 0, "retry": 1, "pending": 2}
    candidates.sort(key=lambda p: (priority.get(p["status"], 99), p["attempts"], p["last_attempt_at"] or 0))
    return candidates[0]


def _pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _acquire_lock(config: KnowledgeForgeConfig, stale_seconds: int = 3600) -> tuple[bool, str]:
    path = _lock_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    reason = "acquired"

    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            created_at = float(data.get("created_at", 0))
            pid = int(data.get("pid", 0))
            if pid and _pid_exists(pid):
                return False, f"Queue already running (pid={pid})"
            reason = "reclaimed-dead-lock" if pid else "reclaimed-empty-lock"
            if created_at and (now - created_at) >= stale_seconds:
                reason = "reclaimed-stale-lock"
        except Exception:
            reason = "reclaimed-bad-lock"
        path.unlink(missing_ok=True)

    path.write_text(json.dumps({"pid": os.getpid(), "created_at": now}), encoding="utf-8")
    return True, reason


def _release_lock(config: KnowledgeForgeConfig) -> None:
    _lock_path(config).unlink(missing_ok=True)


def code_sweep_state_path(config: KnowledgeForgeConfig) -> Path:
    return Path(config.data_dir) / "code_reconcile.json"


def read_code_sweep_state(config: KnowledgeForgeConfig) -> dict[str, Any]:
    try:
        return json.loads(code_sweep_state_path(config).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def reconcile_code_queue(engine: KnowledgeForgeEngine) -> dict[str, Any]:
    """Run a bounded slice of the current daily code sweep with round-robin fairness."""
    from knowledgeforge.ingestion.code_reconcile import reconcile_project

    config = engine.config
    path = code_sweep_state_path(config)
    state = read_code_sweep_state(config)
    projects = {
        project.get("name", Path(project["path"]).name): project
        for project in config.project_paths
    }
    pending = [name for name in state.get("pending", []) if name in projects]
    if not pending:
        if time.time() - state.get("started_at", 0) < 86400:
            return {"status": "idle", "remaining_projects": 0}
        pending = list(projects)
        state = {"started_at": time.time(), "empty": {}}

    deadline = time.monotonic() + min(config.queue_time_budget_seconds, 10)
    remaining = config.queue_max_files_per_run
    counts = {"handled": 0, "written": 0, "removed": 0}
    errors = {}
    for _ in range(len(pending)):
        if remaining <= 0 or time.monotonic() >= deadline:
            break
        name = pending.pop(0)
        try:
            result = reconcile_project(
                engine, {**projects[name], "name": name}, max_files=min(2, remaining),
                deadline=deadline, empty=state["empty"].setdefault(name, {}),
            )
        except Exception as exc:
            logger.exception("Code reconciliation failed for %s", name)
            errors[name] = str(exc)
            pending.append(name)
            # A failed project may already have used its file allowance.
            remaining -= min(2, remaining)
            continue
        for key in counts:
            counts[key] += result[key]
        remaining -= result["handled"]
        if not result["done"]:
            pending.append(name)
        else:
            state["empty"].pop(name, None)

    state["pending"] = pending
    _write_json(path, state)
    if not pending:
        record_chunk_ingest(config)
    if engine.query_log is not None:
        engine.query_log.prune(config.query_log_retention_days)
    return {
        "status": "retry" if errors else "partial" if pending else "ok",
        "remaining_projects": len(pending), **counts, "errors": errors,
    }


def _rest_run_once_url(config: KnowledgeForgeConfig) -> str:
    host = config.rest_host
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    return f"http://{host}:{config.rest_port}/api/v1/queue/run-once"


def run_once_via_api(config: KnowledgeForgeConfig | None = None) -> dict[str, Any]:
    config = config or KnowledgeForgeConfig.load_config()
    request = urllib.request.Request(
        _rest_run_once_url(config),
        data=b"{}",
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    timeout = max(30, int(config.queue_time_budget_seconds or 0) + 120)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except TimeoutError as exc:
        return {"status": "api_timeout", "error": str(exc)}
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), TimeoutError):
            return {"status": "api_timeout", "error": str(exc)}
        return {"status": "api_unavailable", "error": str(exc)}
    except (http.client.RemoteDisconnected, ConnectionError, OSError) as exc:
        return {"status": "api_unavailable", "error": str(exc)}


def run_once(
    config: KnowledgeForgeConfig | None = None,
    engine: KnowledgeForgeEngine | None = None,
) -> dict[str, Any]:
    config = config or KnowledgeForgeConfig.load_config()
    acquired, reason = _acquire_lock(config)
    if not acquired:
        return {"status": "locked", "message": reason}

    try:
        engine = engine or KnowledgeForgeEngine(config)
        query_log = getattr(engine, "query_log", None)
        if query_log is not None:
            try:
                query_log.prune(config.query_log_retention_days)
            except Exception as exc:
                logger.warning("Query log prune failed: %s", exc)
        state = load_state(config)

        project = pick_next_project(state)
        if not project:
            return {
                "status": "idle",
                "message": "No pending projects remain in the ingestion queue.",
            }

        name = project["name"]
        if project["status"] != "running":
            project["status"] = "running"
            project["attempts"] += 1
        project["last_attempt_at"] = time.time()
        save_state(config, state)

        before = next((p for p in engine.list_projects() if p.name == name), None)

        try:
            def persist_progress(snapshot: dict[str, Any]) -> None:
                project["phase"] = snapshot["phase"]
                project["markdown_index"] = snapshot["markdown_index"]
                project["code_index"] = snapshot["code_index"]
                project["markdown_total"] = snapshot["markdown_total"]
                project["code_total"] = snapshot["code_total"]
                project["last_error"] = "; ".join(snapshot["errors"]) if snapshot["errors"] else ""
                project["status"] = "running"
                save_state(config, state)

            result = engine.ingest_project_batch(
                project["path"],
                name,
                state=project,
                full_reindex=False,
                max_files=config.queue_max_files_per_run,
                max_chunks=config.queue_max_chunks_per_run,
                time_budget_seconds=config.queue_time_budget_seconds,
                progress_callback=persist_progress,
            )
            if result["chunks_created"]:
                record_chunk_ingest(config)
            after = next((p for p in engine.list_projects() if p.name == name), None)

            project["phase"] = result["phase"]
            project["markdown_index"] = result["markdown_index"]
            project["code_index"] = result["code_index"]
            project["markdown_total"] = result["markdown_total"]
            project["code_total"] = result["code_total"]

            if result["status"] == "done":
                project["status"] = "done"
                project["last_success_at"] = time.time()
            else:
                project["status"] = "running"

            project["last_error"] = "; ".join(result["errors"]) if result["errors"] else ""

            if result["status"] == "done" and not result["errors"]:
                project["last_error"] = ""

            save_state(config, state)

            status = "ok" if result["status"] == "done" else "partial"
            if result["errors"] and result["status"] == "done":
                status = "ok_with_errors"

            return {
                "status": status,
                "project": name,
                "queue_progress": {
                    "phase": project["phase"],
                    "markdown_index": project["markdown_index"],
                    "code_index": project["code_index"],
                    "markdown_total": project["markdown_total"],
                    "code_total": project["code_total"],
                },
                "before": {
                    "chunks": getattr(before, "total_chunks", 0),
                    "files": getattr(before, "file_count", 0),
                    "status": getattr(before, "status", "unknown"),
                },
                "after": {
                    "chunks": getattr(after, "total_chunks", 0),
                    "files": getattr(after, "file_count", 0),
                    "status": getattr(after, "status", "unknown"),
                },
                "ingest_result": {
                    "files_processed": result["files_processed"],
                    "files_skipped": result["files_skipped"],
                    "chunks_created": result["chunks_created"],
                    "errors": result["errors"],
                    "duration_seconds": result["duration_seconds"],
                },
            }
        except Exception as e:
            project["status"] = "retry"
            project["last_error"] = f"Exception during ingest: {e}"
            save_state(config, state)
            return {
                "status": "retry",
                "project": name,
                "before": {
                    "chunks": getattr(before, "total_chunks", 0),
                    "files": getattr(before, "file_count", 0),
                    "status": getattr(before, "status", "unknown"),
                },
                "after": None,
                "error": str(e),
            }
    finally:
        _release_lock(config)


if __name__ == "__main__":
    import json
    print(json.dumps(run_once(), indent=2))
