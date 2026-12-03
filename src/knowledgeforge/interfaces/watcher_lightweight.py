"""Lightweight filesystem watcher for KnowledgeForge.

This module provides a minimal watcher that uses the REST API instead of
loading the full KnowledgeForgeEngine. Reduces memory usage from ~7GB to ~100MB.
"""
import os
import subprocess
import time
import logging
import threading
from pathlib import Path
from typing import Optional
import requests

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileModifiedEvent, FileCreatedEvent, FileDeletedEvent, FileMovedEvent

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.ingestion.path_rules import is_excluded_code_test, is_tracked_project_file, should_ignore_project_path

logger = logging.getLogger(__name__)


class LightweightWatcher:
    """Minimal filesystem watcher that triggers indexing via REST API.

    Uses ~100MB memory vs ~7GB for the full engine-based watcher.
    Also keeps a tiny in-process queue so many file changes don't flood the API.
    """

    def __init__(self, config: KnowledgeForgeConfig, api_url: str = "http://127.0.0.1:8742"):
        """Initialize lightweight watcher.
        
        Args:
            config: KnowledgeForge configuration
            api_url: Base URL for KnowledgeForge REST API
        """
        self.config = config
        self.api_url = api_url.rstrip("/")
        self._observer: Optional[Observer] = None
        self._running = False
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})
        self._queue: list[str] = []
        self._queue_lock = threading.Lock()
        self._worker_thread: Optional[threading.Thread] = None

    def _is_supported(self, path: str) -> bool:
        """Check if file extension is supported."""
        ext = Path(path).suffix.lower()
        obsidian_exts = (
            {item.lower() for item in self.config.obsidian_extensions}
            if getattr(self.config, "documents_enabled", True)
            else set()
        )
        code_exts = {item.lower() for item in self.config.code_extensions}
        return ext in obsidian_exts or ext in code_exts

    def _project_for_path(self, path: str) -> tuple[str, Path | None]:
        path_obj = Path(path).expanduser().resolve()
        selected_name = ""
        selected_root = None

        for project in self.config.project_paths:
            project_path = project.get("path", "")
            if not project_path:
                continue

            root = Path(project_path).expanduser().resolve()
            try:
                path_obj.relative_to(root)
            except ValueError:
                continue

            if selected_root is None or len(root.parts) > len(selected_root.parts):
                selected_name = str(project.get("name") or "")
                selected_root = root

        return selected_name, selected_root

    def _should_ignore(self, path: str) -> bool:
        """Check project-relative ignore components and ingest overrides."""
        path_obj = Path(path).expanduser().resolve()
        project_name, project_root = self._project_for_path(path)
        root = project_root or Path(self.config.obsidian_vault_path or path_obj.anchor).expanduser().resolve()
        if should_ignore_project_path(path_obj, root, self.config.ignore_patterns):
            return True

        if project_name and project_root:
            override = self.config.get_project_ingest_override(project_name)
            if should_ignore_project_path(path_obj, project_root, override.ignore_patterns):
                return True

            ext = path_obj.suffix.lower()
            obsidian_exts = (
                {item.lower() for item in self.config.obsidian_extensions}
                if getattr(self.config, "documents_enabled", True)
                else set()
            )
            code_exts = {item.lower() for item in self.config.code_extensions}
            if override.skip_markdown and ext in obsidian_exts:
                return True
            if ext in code_exts and (override.skip_code or is_excluded_code_test(
                path_obj, project_root, self.config.get_code_test_patterns(project_name)
            )):
                return True

        return False

    def _index_file(self, path: str) -> bool:
        """Trigger file indexing via REST API."""
        if self._should_ignore(path):
            return True
        try:
            url = f"{self.api_url}/api/v1/ingest"
            project_name, root = self._project_for_path(path)
            if Path(path).suffix.lower() in self.config.code_extensions:
                path_obj = Path(path).absolute()
                if not root or path_obj.is_symlink() or path_obj.resolve() != path_obj:
                    return True
                if not is_tracked_project_file(path_obj, root):
                    return True
            payload = {
                "path": path,
                "project_name": project_name,
                "full_reindex": False
            }

            response = self._session.post(url, json=payload, timeout=120)

            if response.status_code == 200:
                result = response.json()
                logger.info(f"Indexed {path}: {result.get('chunks_created', 0)} chunks")
                return True
            else:
                logger.error(f"Failed to index {path}: HTTP {response.status_code}")
                return False

        except subprocess.CalledProcessError:
            logger.warning("Could not check Git tracking for %s", path)
            return False
        except requests.exceptions.ConnectionError:
            logger.error(f"REST API unavailable at {self.api_url}")
            return False
        except Exception as e:
            logger.error(f"Error indexing {path}: {e}")
            return False

    def _enqueue_file(self, path: str) -> None:
        """Queue a file for serialized ingestion to avoid API flooding."""
        with self._queue_lock:
            if path not in self._queue:
                self._queue.append(path)

    def _worker_loop(self) -> None:
        """Process queued file ingests one at a time."""
        while self._running:
            path = None
            with self._queue_lock:
                if self._queue:
                    path = self._queue.pop(0)
            if not path:
                time.sleep(0.5)
                continue
            if os.path.exists(path):
                logger.info(f"Processing queued file: {path}")
                self._index_file(path)

    def _delete_file(self, path: str) -> bool:
        """Trigger file deletion via REST API.
        
        Args:
            path: Absolute path to deleted file
            
        Returns:
            True if deletion succeeded, False otherwise
        """
        try:
            source_file = os.path.basename(path)
            
            # Delete from active collections only (file could be in either)
            collections = [self.config.code_collection]
            if getattr(self.config, "documents_enabled", True):
                collections.insert(0, self.config.docs_collection)

            for collection in collections:
                url = f"{self.api_url}/api/v1/collections/{collection}/documents"
                params = {"source_file": source_file}
                
                response = self._session.delete(url, params=params, timeout=10)
                
                if response.status_code == 200:
                    result = response.json()
                    deleted = result.get('deleted', 0)
                    if deleted > 0:
                        logger.info(f"Deleted {deleted} chunks for {source_file} from {collection}")
                        
            return True
            
        except requests.exceptions.ConnectionError:
            logger.error(f"REST API unavailable at {self.api_url}")
            return False
        except Exception as e:
            logger.error(f"Error deleting {path}: {e}")
            return False

    def start(self) -> None:
        """Start watching configured directories."""
        self._observer = Observer()
        handler = _LightweightHandler(self)
        
        # Watch Obsidian vault
        if (
            getattr(self.config, "documents_enabled", True)
            and self.config.obsidian_vault_path
            and os.path.isdir(self.config.obsidian_vault_path)
        ):
            self._observer.schedule(handler, self.config.obsidian_vault_path, recursive=True)
            logger.info(f"Watching vault: {self.config.obsidian_vault_path}")

        # Watch code projects
        for proj in self.config.project_paths:
            proj_path = proj.get("path", "")
            if proj_path and os.path.isdir(proj_path):
                self._observer.schedule(handler, proj_path, recursive=True)
                logger.info(f"Watching project: {proj_path}")

        self._observer.start()
        self._running = True
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_thread.start()
        logger.info("Lightweight watcher started (REST API mode)")

    def stop(self) -> None:
        """Stop watching."""
        self._running = False
        if self._observer:
            self._observer.stop()
            self._observer.join()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2)
        self._session.close()
        logger.info("Lightweight watcher stopped")

    def is_running(self) -> bool:
        """Check if watcher is running."""
        return self._running


class _LightweightHandler(FileSystemEventHandler):
    """Handles file events with debouncing - REST API version."""

    def __init__(self, watcher: LightweightWatcher):
        self.watcher = watcher
        self._pending: dict = {}  # path -> timestamp
        self._lock = threading.Lock()
        self._timer: Optional[threading.Timer] = None

    def on_modified(self, event):
        if event.is_directory:
            return
        self._schedule(event.src_path)

    def on_created(self, event):
        if event.is_directory:
            return
        self._schedule(event.src_path)

    def on_deleted(self, event):
        if event.is_directory:
            return
        path = event.src_path
        if self.watcher._should_ignore(path) or not self.watcher._is_supported(path):
            return
        logger.info(f"File deleted: {path}")
        self.watcher._delete_file(path)

    def on_moved(self, event):
        if event.is_directory:
            return
        # Treat as delete + create
        self.on_deleted(type('Event', (), {'is_directory': False, 'src_path': event.src_path})())
        self._schedule(event.dest_path)

    def _schedule(self, path: str):
        """Schedule a debounced re-ingestion."""
        if self.watcher._should_ignore(path) or not self.watcher._is_supported(path):
            return

        with self._lock:
            self._pending[path] = time.time()

        # Reset debounce timer
        if self._timer:
            self._timer.cancel()
        self._timer = threading.Timer(
            self.watcher.config.watch_debounce_seconds, 
            self._process_pending
        )
        self._timer.daemon = True
        self._timer.start()

    def _process_pending(self):
        """Process all pending file changes."""
        with self._lock:
            paths = list(self._pending.keys())
            self._pending.clear()

        for path in paths:
            if os.path.exists(path):
                logger.info(f"Queueing changed file: {path}")
                self.watcher._enqueue_file(path)
