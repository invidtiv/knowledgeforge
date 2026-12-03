"""Central KnowledgeForge engine that orchestrates all components.

This is the main entry point for both MCP and REST interfaces.
It knows nothing about transport layers - it's a pure Python class that
coordinates the vector store, embedder, parsers, and discovery system.
"""

import time
import json
import logging
import os
import subprocess
import sys
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from knowledgeforge.auth.sanitizer import sanitize_text
from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.embedder import Embedder
from knowledgeforge.core.keyword_index import KeywordIndex
from knowledgeforge.core.memory_registry import MemoryRegistry
from knowledgeforge.core.query_log import QueryLog, timestamp
from knowledgeforge.core.ranking import RankingParameters, fuse, informative_share, terms
from knowledgeforge.core.store import VectorStore
from knowledgeforge.core.models import (
    Chunk, Discovery, SearchResult, SearchResponse, IngestResult, ProjectInfo,
    SearchKnowledgeResponse, SearchSnippet, SemanticRecord, MemoryCard,
    ConversationExchange, MemoryCardAnswer, MemoryCardAnswerSelection,
    MemoryCardFinding,
)
from knowledgeforge.ingestion.path_rules import is_excluded_code_test, should_ignore_project_path
from knowledgeforge.ingestion.obsidian import ObsidianParser
from knowledgeforge.ingestion.code import CodeParser
from knowledgeforge.discovery.manager import DiscoveryManager
from knowledgeforge.discovery.promoter import DiscoveryPromoter
from knowledgeforge.ingestion.chunker import compute_file_hash
from knowledgeforge.ingestion.ob1 import OB1Parser
from knowledgeforge.bridges.ob1_bridge import OB1Bridge
from knowledgeforge.ingestion.fingerprint import content_fingerprint
from knowledgeforge.ingestion.enrichment import MetadataEnricher

logger = logging.getLogger(__name__)
VECTOR_UNAVAILABLE_NOTE = "Vector search was unavailable for this request. Results use keyword search only."

# Synonym expansion for search enrichment
SYNONYMS = {
    "auth": ["authentication", "authorization", "login", "JWT", "token", "session", "OAuth"],
    "db": ["database", "SQL", "query", "connection", "pool", "migration"],
    "api": ["endpoint", "route", "handler", "REST", "request", "response"],
    "ui": ["frontend", "component", "render", "DOM", "CSS", "layout"],
    "test": ["testing", "unittest", "pytest", "assertion", "mock", "fixture"],
    "deploy": ["deployment", "CI/CD", "Docker", "Kubernetes", "production"],
    "perf": ["performance", "optimization", "speed", "latency", "throughput"],
    "err": ["error", "exception", "bug", "crash", "failure", "traceback"],
}


class KnowledgeForgeEngine:
    """Central engine that ties all KnowledgeForge components together.

    This is the single entry point that both MCP and REST interfaces call.
    It knows nothing about transport layers - it's a pure Python class.
    """

    def __init__(self, config: KnowledgeForgeConfig, *, reconcile_on_startup: bool = True):
        """Initialize the KnowledgeForge engine with all components.

        Args:
            config: KnowledgeForge configuration instance
        """
        self.config = config
        self.embedder = Embedder(
            config.embedding_model,
            config.embedding_device,
            provider=config.embedding_provider,
            openai_api_key=config.openai_api_key,
            openrouter_api_key=config.openrouter_api_key,
        )
        self.store = VectorStore(config.chroma_persist_dir)
        self.keyword_index = KeywordIndex(config.keyword_index_path)
        self.memory_registry = MemoryRegistry(config.memory_registry_path)
        self.query_log = QueryLog(config.data_dir) if config.query_log_enabled else None

        # Initialize parsers only if paths are configured
        self.obsidian_parser = None
        if getattr(config, "documents_enabled", True) and config.obsidian_vault_path:
            self.obsidian_parser = ObsidianParser(config.obsidian_vault_path, config)

        self.code_parser = CodeParser(config)

        self.ob1_parser = None
        if getattr(config, 'ob1_supabase_url', None) and getattr(config, 'ob1_supabase_key', None):
            self.ob1_parser = OB1Parser(
                supabase_url=config.ob1_supabase_url,
                supabase_key=config.ob1_supabase_key,
                access_key=getattr(config, 'ob1_access_key', ''),
            )

        self.ob1_bridge = None
        if config.ob1_supabase_url and config.ob1_supabase_key and config.ob1_auto_ingest:
            self.ob1_bridge = OB1Bridge(
                supabase_url=config.ob1_supabase_url,
                supabase_key=config.ob1_supabase_key,
                access_key=config.ob1_access_key,
            )
            logger.info("OB1 auto-ingest bridge initialized")

        self.metadata_enricher = None
        enrichment_key = getattr(config, 'enrichment_api_key', None)
        if enrichment_key:
            self.metadata_enricher = MetadataEnricher(
                api_key=enrichment_key,
                model=getattr(config, 'enrichment_model', 'gpt-4o-mini'),
            )

        self.discovery_manager = DiscoveryManager(self.store, self.embedder, config, self.keyword_index)

        self.discovery_promoter = None
        if config.obsidian_vault_path:
            self.discovery_promoter = DiscoveryPromoter(
                config.obsidian_vault_path,
                config.obsidian_discoveries_folder
            )

        if reconcile_on_startup:
            self._bootstrap_keyword_index()
        logger.info("KnowledgeForgeEngine initialized successfully")

    def _small_index_collections(self) -> list[str]:
        return [
            self.config.discoveries_collection, self.config.facts_collection,
            self.config.runbooks_collection, self.config.project_overviews_collection,
            self.config.memory_cards_collection,
        ]

    def _index_collections(self) -> list[str]:
        return self._filter_enabled_collections([
            self.config.docs_collection, self.config.code_collection, self.config.conversations_collection,
            *self._small_index_collections(),
        ])

    def _bootstrap_keyword_index(self) -> None:
        for collection in self._small_index_collections():
            try:
                self.reconcile_keyword_index(collection)
            except Exception:
                logger.warning("Keyword index reconciliation failed for %s", collection, exc_info=True)

    def reconcile_keyword_index(self, collection: str | None = None, *, dry_run: bool = False) -> dict:
        """Repair missing and orphan keyword IDs using the vector store as source."""
        enabled = self._index_collections()
        if collection is not None and collection not in enabled:
            raise ValueError(f"Unknown or disabled collection: {collection}")
        selected = [collection] if collection is not None else enabled
        counts = self.store.collection_counts()
        report = {}
        for name in selected:
            if self._collection_is_keyword_only(name):
                report[name] = {"skipped": "keyword-only"}
                continue
            vector_ids = self.store.collection_ids(name) if name in counts else set()
            keyword_ids = self.keyword_index.collection_ids(name)
            missing = sorted(vector_ids - keyword_ids)
            orphans = sorted(keyword_ids - vector_ids)
            report[name] = {"missing": len(missing), "orphans": len(orphans)}
            if dry_run:
                continue
            if orphans and name not in counts:
                # A missing Chroma collection could indicate an unavailable store.
                raise RuntimeError(f"Cannot delete orphans from {name}: vector collection is missing")
            for offset in range(0, len(missing), 500):
                batch = missing[offset:offset + 500]
                data = self.store.get(name, ids=batch)
                if set(data["ids"]) != set(batch):
                    raise RuntimeError(f"Vector records changed during reconciliation of {name}")
                self.keyword_index.upsert_chunks(name, data["ids"], data["documents"], data["metadatas"])
            if orphans:
                # Recheck persisted IDs before deleting in case an ingest committed above.
                current = self.store.collection_ids(name)
                self.keyword_index.delete_by_ids(name, [chunk_id for chunk_id in orphans if chunk_id not in current])
            if missing or orphans:
                logger.info("Keyword reconciliation for %s: %s", name, report[name])
        return report

    def migrate_project_aliases(self, *, dry_run: bool = True) -> dict:
        """Apply an approved configuration map to existing records offline."""
        aliases = {name.strip().casefold(): project.strip()
                   for name, project in self.config.project_aliases.items() if name.strip() and project.strip()}
        if not aliases:
            return {"registry": 0, "vectors": {}, "keyword": 0}
        registry = self.memory_registry.migrate_project_aliases(aliases, dry_run=True)
        vectors = {
            name: self.store.migrate_project_aliases(name, aliases, dry_run=dry_run)
            for name in self._index_collections() if not self._collection_is_keyword_only(name)
        }
        keyword = self.keyword_index.migrate_project_aliases(aliases, dry_run=dry_run)
        if not dry_run:
            self.memory_registry.migrate_project_aliases(aliases, dry_run=False)
        return {"registry": registry, "vectors": vectors, "keyword": keyword}

    def get_index_parity(self) -> dict[str, dict]:
        vector_counts = self.store.collection_counts()
        keyword_counts = self.keyword_index.collection_counts()
        report = {}
        for name in self._index_collections():
            keyword = keyword_counts.get(name, 0)
            vector = None if self._collection_is_keyword_only(name) else vector_counts.get(name, 0)
            drift = abs(vector - keyword) / max(vector, 1) if vector is not None else 0.0
            report[name] = {
                "vector_count": vector, "keyword_count": keyword,
                "parity": "ok" if not drift else "drift", "drift_fraction": drift,
            }
        return report

    def _embed_for_ingest(self, texts: list[str]) -> list[list[float]]:
        """Embed documents using the configured ingest batch size."""
        if not texts:
            return []

        batch_size = max(1, int(self.config.embedding_batch_size or 1))
        return self.embedder.embed_batch(
            texts,
            batch_size=batch_size,
            is_query=False,
        )

    def _embed_code_chunks(self, texts: list[str]) -> list[list[float]]:
        cache_path = getattr(self.config, "code_embedding_cache_path", "")
        if not cache_path:
            return self._embed_for_ingest(texts)

        from hashlib import sha256
        from struct import unpack

        cache_uri = Path(cache_path).expanduser().resolve().as_uri() + "?mode=ro"
        provider = self.embedder._resolved_provider()
        model = self.embedder.model_name
        cached = {}
        with closing(sqlite3.connect(cache_uri, uri=True)) as db:
            for index, text in enumerate(texts):
                digest = sha256(text.encode()).hexdigest()
                row = db.execute(
                    "SELECT vector FROM embeddings WHERE provider=? AND model=? AND digest=?",
                    (provider, model, digest),
                ).fetchone()
                if row is not None:
                    cached[index] = list(unpack(f"<{self.embedder.dimension}f", row[0]))

        missing = [text for index, text in enumerate(texts) if index not in cached]
        fresh = iter(self._embed_for_ingest(missing))
        return [cached[index] if index in cached else next(fresh) for index in range(len(texts))]

    def _should_ignore_project_path(
        self,
        path: Path,
        project_root: Path,
        ignore_patterns: list[str],
    ) -> bool:
        """Check whether a project-relative path should be excluded from ingest."""
        return should_ignore_project_path(path, project_root, ignore_patterns)

    def _scan_project_files(self, project_path: str, project_name: str) -> dict[str, list[str]]:
        """Scan a project once and return sorted markdown/code file lists."""
        root = Path(project_path)
        override = self.config.get_project_ingest_override(project_name)
        ignore_patterns = list(self.config.ignore_patterns) + list(override.ignore_patterns)
        obsidian_exts = (
            {ext.lower() for ext in self.config.obsidian_extensions}
            if self._documents_enabled()
            else set()
        )
        code_exts = {ext.lower() for ext in self.config.code_extensions}
        test_patterns = self.config.get_code_test_patterns(project_name)

        markdown_files: list[str] = []
        code_files: list[str] = []

        if (root / ".git").exists():
            tracked = subprocess.check_output(
                ["git", "-C", str(root), "ls-files", "-z", "--cached", "--deduplicate"]
            )
            resolved_root = root.resolve()
            paths = []
            for entry in tracked.split(b"\0"):
                if not entry:
                    continue
                relative = Path(os.fsdecode(entry))
                path = root / relative
                if path.is_file() and path.resolve() == resolved_root / relative:
                    paths.append(path)
        else:
            paths = []
            for dirpath, dirnames, filenames in os.walk(root):
                current = Path(dirpath)
                dirnames[:] = sorted(
                    name for name in dirnames
                    if not self._should_ignore_project_path(current / name, root, ignore_patterns)
                )
                paths.extend(current / name for name in sorted(filenames))

        for file_path in paths:
            if self._should_ignore_project_path(file_path, root, ignore_patterns):
                continue
            ext = file_path.suffix.lower()
            if not override.skip_markdown and ext in obsidian_exts:
                markdown_files.append(str(file_path))
            elif (not override.skip_code and ext in code_exts
                  and not is_excluded_code_test(file_path, root, test_patterns)):
                code_files.append(str(file_path))

        return {
            "markdown": markdown_files,
            "code": code_files,
        }

    def _project_markdown_store_path(self, file_path: str) -> str:
        """Return the stored docs-collection path for a project markdown file."""
        if not self.obsidian_parser:
            return file_path
        return os.path.relpath(file_path, self.obsidian_parser.vault_path)

    def _project_for_file_path(self, path: Path) -> tuple[str, Path | None]:
        path_obj = path.expanduser().resolve()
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

    def _canonical_project_name(self, project: str | None) -> str | None:
        if not project:
            return project

        candidate = str(project).strip()
        candidate_key = candidate.casefold()
        for alias, canonical in getattr(self.config, "project_aliases", {}).items():
            if alias.strip().casefold() == candidate_key:
                return canonical.strip()

        for configured in self.config.project_paths:
            name = str(configured.get("name") or "")
            project_path = str(configured.get("path") or "")
            aliases = {name.lower()}
            if project_path:
                aliases.add(Path(project_path).name.lower())
            if candidate_key in aliases:
                return name

        return candidate

    @staticmethod
    def _normalize_project_name(project: str | None) -> str:
        return str(project or "").strip().casefold()

    def _metadata_matches_project(self, metadata: dict, project: str | None) -> bool:
        target = self._normalize_project_name(project)
        if not target:
            return True

        for key in (
            "project_normalized",
            "project",
            "project_name",
            "frontmatter_project",
        ):
            value = metadata.get(key)
            if value and self._normalize_project_name(str(value)) == target:
                return True
        return False

    @staticmethod
    def _apply_project_name(file_chunk_list: list[Chunk], project_name: str) -> None:
        """Tag chunks with their configured project when ingestion has that context."""
        if not project_name:
            return

        for chunk in file_chunk_list:
            chunk.project_name = project_name
            if not chunk.frontmatter_project:
                chunk.frontmatter_project = project_name

    def _get_existing_file_hash(self, collection: str, file_path: str) -> str:
        if self._collection_is_keyword_only(collection):
            return self.keyword_index.get_file_hash(collection, file_path)

        for metadata_key in ("file_path", "source_file"):
            result = self.store.get(collection, where={metadata_key: file_path}, limit=1)
            for meta in result.get("metadatas", []):
                if not meta:
                    continue
                content_hash = meta.get("content_hash") or meta.get("source_file_hash")
                if content_hash:
                    return str(content_hash)
        return ""

    def _collection_is_keyword_only(self, collection: str) -> bool:
        keyword_only = getattr(self.config, "keyword_only_collections", []) or []
        return collection in set(keyword_only)

    def _documents_enabled(self) -> bool:
        return bool(getattr(self.config, "documents_enabled", True))

    def _filter_enabled_collections(self, collections: list[str]) -> list[str]:
        if self._documents_enabled():
            return collections
        return [
            collection
            for collection in collections
            if collection != self.config.docs_collection
        ]

    def _store_chunk_list(
        self,
        collection: str,
        file_chunk_list: list[Chunk],
        existing_hashes: dict[str, str] | None = None,
    ) -> IngestResult:
        """Embed and upsert one file's chunk list into the target collection."""
        if not file_chunk_list:
            return IngestResult(
                files_processed=0,
                files_skipped=1,
                chunks_created=0,
                errors=[],
                duration_seconds=0,
            )

        file_path = file_chunk_list[0].file_path
        file_hash = file_chunk_list[0].content_hash
        keyword_only = self._collection_is_keyword_only(collection)

        if existing_hashes and file_path in existing_hashes:
            if existing_hashes[file_path] == file_hash:
                return IngestResult(
                    files_processed=0,
                    files_skipped=1,
                    chunks_created=0,
                    errors=[],
                    duration_seconds=0,
                )

            if not keyword_only:
                self.store.delete_by_file_path(collection, file_path)
            self.keyword_index.delete_by_file_path(collection, file_path)

        contents = [chunk.content for chunk in file_chunk_list]
        ids = [chunk.chunk_id for chunk in file_chunk_list]
        metadatas = [chunk.to_metadata() for chunk in file_chunk_list]

        if keyword_only:
            self.keyword_index.delete_by_file_path(collection, file_path)
        else:
            embed = (self._embed_code_chunks if collection == self.config.code_collection
                     else self._embed_for_ingest)
            embeddings = embed(contents)
            self.store.add(collection, ids, contents, embeddings, metadatas)
        self.keyword_index.upsert_chunks(collection, ids, contents, metadatas)

        if existing_hashes is not None:
            existing_hashes[file_path] = file_hash

        return IngestResult(
            files_processed=1,
            files_skipped=0,
            chunks_created=len(file_chunk_list),
            errors=[],
            duration_seconds=0,
        )

    # === SEARCH ===

    @contextmanager
    def _record_search(self, query, project, surface, tool, args):
        event = {
            "surface": surface, "tool": tool, "query": query, "project": project,
            "args_json": args, "collections": [], "n_candidates": 0, "n_returned": 0,
            "embed_ms": 0.0, "errors_json": [], "results_json": [],
        }
        started = time.perf_counter()
        try:
            yield event
        except Exception as exc:
            if not any(error["leg"] == "embedding" for error in event["errors_json"]):
                event["errors_json"].append({"leg": "request", "type": type(exc).__name__})
            raise
        finally:
            event["latency_ms"] = (time.perf_counter() - started) * 1000
            event["ts"] = timestamp()
            self._write_query_log("append", event)

    def _write_query_log(self, method, *args):
        query_log = getattr(self, "query_log", None)
        if query_log is not None:
            try:
                getattr(query_log, method)(*args)
            except Exception as exc:
                logger.warning("Query log %s failed: %s", method, exc)

    def _search_embedding(self, query, event):
        started = time.perf_counter()
        try:
            for attempt in range(2):
                try:
                    return self.embedder.embed_query(query)
                except Exception as exc:
                    error = {"leg": "embedding", "type": type(exc).__name__}
                    event["errors_json"].append(error)
                    transient = isinstance(exc, httpx.TransportError) or (
                        isinstance(exc, httpx.HTTPStatusError) and 500 <= exc.response.status_code < 600
                    )
                    if not attempt and transient:
                        error["retry"] = True
                        time.sleep(0.1)
                    else:
                        error["fallback"] = "keyword_only"
                        logger.warning("Query embedding unavailable (%s)", type(exc).__name__)
                        return None
        finally:
            event["embed_ms"] = (time.perf_counter() - started) * 1000

    def _ranking_parameters(self, query: str, event: dict, collections: list[str]) -> RankingParameters:
        cfg = self.config
        try:
            weights, query_idf = self.keyword_index.informative_term_weights(
                terms(query), cfg.search_rescue_max_df_fraction, cfg.search_rescue_max_df_count,
            )
        except Exception as exc:
            event["errors_json"].append({"leg": "keyword", "collections": collections,
                                         "type": type(exc).__name__})
            logger.warning("Keyword evidence lookup failed: %s", exc)
            weights, query_idf = {}, 0.0
        return RankingParameters(
            query=query, k=cfg.search_rrf_k, vector_weight=cfg.search_vector_weight,
            keyword_weight=cfg.search_keyword_weight, min_cosine=cfg.search_min_cosine,
            informative_weights=weights, query_idf=query_idf, min_idf_share=cfg.search_rescue_min_idf_share,
        )

    def _logged_result(self, rank, result, detail):
        metadata = result.metadata or {}
        ref, path, _, _ = self._snippet_reference(result, detail.get("chunk_id"))
        return {
            "rank": rank, "collection": result.collection, "chunk_id": detail["chunk_id"],
            "project": metadata.get("project") or metadata.get("project_name") or metadata.get("frontmatter_project"),
            "title": metadata.get("title"), "ref": ref, "file_path": path, "score": result.score,
            "cosine": detail.get("cosine"), "bm25": detail.get("bm25"), "kw_rank": detail.get("kw_rank"),
        }

    def search(
        self,
        query: str,
        project: str = None,
        max_results: int = 6,
        min_score_threshold: float = 0.35,
        collections: list[str] = None,
        tags: list[str] = None,
        language: str = None,
        category: str = None,
        confirmed_only: bool = False,
        n_results: int = None,
        min_score: float = None,
        *,
        surface: str = "cli",
        tool: str = "search",
        include_conversations: bool = True,
    ) -> SearchResponse:
        """Hybrid search with global rank fusion and independent evidence checks.

        The minimum score filters the fused rank score. Cosine similarity and
        response confidence describe relevance evidence separately.
        """
        args = {
            "max_results": max_results, "min_score_threshold": min_score_threshold,
            "collections": collections, "tags": tags, "language": language,
            "category": category, "confirmed_only": confirmed_only, "n_results": n_results,
            "min_score": min_score, "project": project,
        }
        with self._record_search(query, project, surface, tool, args) as event:
            start_time = time.time()

            # Backward-compatible aliases.
            if n_results is not None:
                max_results = n_results
            if min_score is not None:
                min_score_threshold = min_score
            project = self._canonical_project_name(project)

            default_collections = collections is None
            if default_collections:
                collections = [
                    self.config.facts_collection,
                    self.config.runbooks_collection,
                    self.config.project_overviews_collection,
                    self.config.memory_cards_collection,
                    self.config.docs_collection,
                    self.config.code_collection,
                    self.config.discoveries_collection,
                ]
                if include_conversations:
                    collections.append(self.config.conversations_collection)
            collections = self._filter_enabled_collections(collections)
            event["collections"] = collections
            event["project"] = project
            if not collections:
                return SearchResponse(
                    query=query,
                    results=[],
                    total_results=0,
                    search_time_ms=round((time.time() - start_time) * 1000, 2),
                )

            cfg = self.config
            candidate_count = max(cfg.search_vector_candidates, max_results * cfg.search_candidates_per_result)
            vector_collections = [name for name in collections if not self._collection_is_keyword_only(name)]
            query_embedding = self._search_embedding(query, event) if vector_collections else None
            vector_unavailable = bool(vector_collections) and query_embedding is None
            if vector_unavailable:
                vector_collections = []
            keyword_filters = {
                name: self._build_keyword_filter(name, project, tags, language, category, confirmed_only)
                for name in collections
            }
            groups = [collections]
            if default_collections:
                groups = [
                    [name for name in collections if name != cfg.code_collection],
                    [name for name in collections if name == cfg.code_collection],
                ]
                groups = [group for group in groups if group]

            vector_hits = []
            with ThreadPoolExecutor(max_workers=len(vector_collections) + len(groups)) as executor:
                keyword_jobs = [
                    (group, executor.submit(
                        self.keyword_index.search_global, query,
                        {name: keyword_filters[name] for name in group},
                        max(cfg.search_keyword_candidates, max_results), project=project,
                    ))
                    for group in groups
                ]
                vector_jobs = {
                    executor.submit(
                        self.store.query, collection=name, query_embedding=query_embedding,
                        n_results=candidate_count,
                        where=self._build_where_filter(name, project, tags, language, category, confirmed_only),
                    ): name for name in vector_collections
                }
                for future, name in vector_jobs.items():
                    used_fallback = False
                    try:
                        raw = future.result()
                    except Exception as exc:
                        error = {"leg": "vector", "collection": name, "type": type(exc).__name__}
                        event["errors_json"].append(error)
                        logger.warning("Vector search failed for collection '%s': %s", name, exc)
                        if not project:
                            continue
                        error["fallback"] = "unfiltered"
                        try:
                            raw = self.store.query(
                                collection=name, query_embedding=query_embedding,
                                n_results=max(max_results * 20, 100),
                                where=self._build_where_filter(name, None, tags, language, category, confirmed_only),
                            )
                        except Exception as retry_exc:
                            error["fallback_error"] = type(retry_exc).__name__
                            logger.warning("Vector search fallback failed for collection '%s': %s", name, retry_exc)
                            continue
                        used_fallback = True

                    if raw.get("ids"):
                        for chunk_id, content, metadata, distance in zip(
                            raw["ids"][0], raw["documents"][0], raw["metadatas"][0], raw["distances"][0]
                        ):
                            if used_fallback and not self._metadata_matches_project(metadata or {}, project):
                                continue
                            vector_hits.append({
                                "collection": name, "chunk_id": chunk_id, "content": content or "",
                                "metadata": metadata or {}, "cosine": 1.0 - float(distance),
                            })
                keyword_results = []
                for group, job in keyword_jobs:
                    try:
                        keyword_results.append(job.result())
                    except Exception as exc:
                        event["errors_json"].append({"leg": "keyword", "collections": group,
                                                     "type": type(exc).__name__})
                        logger.warning("Keyword leg failed: %s", exc)
                        keyword_results.append([])

            parameters = self._ranking_parameters(query, event, collections)
            eligible = []
            candidates = set()
            for group, keyword_hits in zip(groups, keyword_results):
                group_vectors = self._rankable_hits(
                    [hit for hit in vector_hits if hit["collection"] in group]
                )
                keyword_hits = self._rankable_hits(keyword_hits)
                candidates.update((hit["collection"], hit["chunk_id"])
                                  for hit in group_vectors + keyword_hits)
                ranked = fuse(group_vectors, keyword_hits, parameters)
                eligible.extend(self._collapse_search_hits(ranked, min_score_threshold))
            event["n_candidates"] = len(candidates)
            if default_collections:
                hits = self._select_default_search_hits(eligible, max_results)
            else:
                hits = eligible[:max_results]
            results = [
                SearchResult(
                    content=hit["content"], score=round(hit["score"], 4), metadata=hit["metadata"],
                    collection=hit["collection"], similarity=hit.get("cosine"),
                    matched_terms=hit["matched_terms"], chunk_id=hit["chunk_id"],
                )
                for hit in hits
            ]
            event["n_returned"] = len(results)
            event["results_json"] = [
                self._logged_result(rank, result, detail)
                for rank, (result, detail) in enumerate(zip(results, hits), 1)
            ]
            search_time = (time.time() - start_time) * 1000
            logger.info("Hybrid search completed: query='%s...', results=%s, time=%.2fms",
                        sanitize_text(query)[:50], len(results), search_time)
            return SearchResponse(
                query=query, results=results, total_results=len(eligible),
                search_time_ms=round(search_time, 2),
                confidence="low" if vector_unavailable else self._search_confidence(
                    results, parameters.informative_weights, parameters.query_idf,
                ),
                note=VECTOR_UNAVAILABLE_NOTE if vector_unavailable else "",
            )

    def _select_default_search_hits(self, eligible: list[dict], limit: int) -> list[dict]:
        code_collection = self.config.code_collection
        notes = [hit for hit in eligible if hit["collection"] != code_collection][:limit]
        remaining = limit - len(notes)
        if not remaining:
            return notes
        code = [hit for hit in eligible if hit["collection"] == code_collection]
        return notes + code[:remaining]

    def _rankable_hits(self, hits: list[dict]) -> list[dict]:
        active = []
        for hit in hits:
            metadata = hit["metadata"]
            status = metadata.get("status", "active")
            trust = {"T1": 1.0, "T2": 0.95, "T3": 0.85, "T4": 0.70}.get(
                metadata.get("trust_level"), 0.70
            )
            if hit["collection"] == self.config.memory_cards_collection:
                if status in {"superseded", "deprecated", "cancelled"}:
                    continue
                trust *= {
                    "active_verified": 1.00, "verified": 1.00, "current": 1.00, "active": 0.95,
                    "resolved": 0.90, "failed": 0.88, "active_unverified": 0.84,
                    "open_unverified": 0.78, "historical": 0.58, "superseded_candidate": 0.45,
                }.get(status, 0.70)
                if not metadata.get("current_truth"):
                    trust *= 0.95
            elif status != "active":
                continue
            active.append({**hit, "trust": trust})
        return active

    def _collapse_search_hits(self, hits: list[dict], min_score: float) -> list[dict]:
        eligible, titles, files, contents = [], set(), Counter(), set()
        for hit in hits:
            if hit["score"] < min_score:
                continue
            metadata = hit["metadata"]
            title = " ".join(str(metadata.get("title") or "").casefold().split())
            path = metadata.get("file_path") or metadata.get("source_file")
            content = " ".join(hit["content"].casefold().split())
            if content in contents or (title and title in titles):
                continue
            if path and files[path] >= self.config.search_max_chunks_per_file:
                continue
            eligible.append(hit)
            contents.add(content)
            if path:
                files[path] += 1
            if title:
                titles.add(title)
        return eligible

    def _search_confidence(self, results: list[SearchResult], weights: dict[str, float], query_idf: float) -> str:
        if not results:
            return "low"
        first = results[0]
        cosine = first.similarity if first.similarity is not None else -1
        coverage = informative_share(first.matched_terms, weights, query_idf)
        if cosine >= self.config.search_high_cosine and coverage >= self.config.search_high_term_coverage:
            return "high"
        if (cosine >= self.config.search_min_cosine and coverage > 0) or (
            coverage >= self.config.search_high_term_coverage
        ):
            return "medium"
        return "low"

    def _build_keyword_filter(
        self,
        collection: str,
        project: str = None,
        tags: list[str] = None,
        language: str = None,
        category: str = None,
        confirmed_only: bool = False,
    ) -> dict:
        """Build keyword index filters with the same semantics as vector search."""
        filters = {} if collection == self.config.memory_cards_collection else {"status": "active"}

        if collection in [self.config.facts_collection, self.config.runbooks_collection, self.config.project_overviews_collection]:
            if project:
                filters["project"] = project
            if tags:
                filters["tags"] = tags

        elif collection == self.config.memory_cards_collection:
            if project:
                filters["project"] = project
            if category:
                filters["category"] = category
            if tags:
                filters["tags"] = tags

        elif collection == self.config.docs_collection:
            if project:
                filters["project"] = project
            if tags:
                filters["tags"] = tags

        elif collection == self.config.code_collection:
            if project:
                filters["project_name"] = project
            if language:
                filters["language"] = language

        elif collection == self.config.discoveries_collection:
            if project:
                filters["project"] = project
            if category:
                filters["category"] = category
            if confirmed_only:
                filters["confirmed"] = True

        elif collection == self.config.conversations_collection:
            if project:
                filters["project"] = project
            if category:
                filters["category"] = category

        return filters

    def _build_where_filter(self, collection, project, tags, language, category, confirmed_only):
        """Build ChromaDB where filter based on parameters and collection type."""
        filters = [{"project_norm": self._normalize_project_name(project)}] if project else []
        if collection != self.config.memory_cards_collection:
            filters.append({"status": "active"})

        if collection in [self.config.facts_collection, self.config.runbooks_collection, self.config.project_overviews_collection]:
            if tags:
                filters.append({"tags": {"$contains": tags[0]}})

        elif collection == self.config.memory_cards_collection:
            if category:
                filters.append({"category": category})
            if tags:
                filters.append({"tags": {"$contains": tags[0]}})

        elif collection == self.config.docs_collection:
            if tags:
                # ChromaDB can only do simple contains for single tag
                # For multiple tags, we'd need to do post-filtering
                filters.append({"frontmatter_tags": {"$contains": tags[0]}})

        elif collection == self.config.code_collection:
            if language:
                filters.append({"language": language})

        elif collection == self.config.discoveries_collection:
            if category:
                filters.append({"category": category})
            if confirmed_only:
                filters.append({"confirmed": True})

        elif collection == self.config.conversations_collection:
            if category:
                filters.append({"category": category})

        if not filters:
            return None
        elif len(filters) == 1:
            return filters[0]
        else:
            return {"$and": filters}

    def _score_with_boost(self, result: SearchResult) -> float:
        """Apply boosting to search scores.
        Boost confirmed critical discoveries.

        Args:
            result: Search result to score

        Returns:
            Boosted score (capped at 1.0)
        """
        score = result.score
        if result.collection == self.config.discoveries_collection:
            meta = result.metadata
            if meta.get("confirmed", False):
                score *= 1.1  # 10% boost for confirmed
            if meta.get("severity") == "critical":
                score *= 1.05  # 5% boost for critical
        return min(score, 1.0)  # Cap at 1.0

    def search_snippets(
        self,
        query: str,
        project: str = None,
        max_results: int = 6,
        min_score_threshold: float = 0.35,
        collections: list[str] = None,
        tags: list[str] = None,
        language: str = None,
        category: str = None,
        confirmed_only: bool = False,
        *,
        surface: str = "cli",
        tool: str = "search_knowledge",
    ) -> list[SearchSnippet]:
        """Return the existing REST list shape with enriched snippets."""
        return self.search_knowledge(
            query=query, project=project, max_results=max_results, min_score_threshold=min_score_threshold,
            collections=collections, tags=tags, language=language, category=category,
            confirmed_only=confirmed_only, surface=surface, tool=tool,
        ).results

    def search_knowledge(
        self,
        query: str,
        project: str = None,
        max_results: int = 6,
        min_score_threshold: float = 0.35,
        collections: list[str] = None,
        tags: list[str] = None,
        language: str = None,
        category: str = None,
        confirmed_only: bool = False,
        *,
        surface: str = "cli",
        tool: str = "search_knowledge",
    ) -> SearchKnowledgeResponse:
        """Search once and attach tool-facing evidence and context references."""
        response = self.search(
            query=query,
            project=project,
            max_results=max_results,
            min_score_threshold=min_score_threshold,
            collections=collections,
            tags=tags,
            language=language,
            category=category,
            confirmed_only=confirmed_only,
            surface=surface,
            tool=tool,
            include_conversations=False,
        )

        note = response.note
        if not response.results and not note:
            note = "No matching results were found."
            if project:
                note = self._empty_project_note(project, note)
        return SearchKnowledgeResponse(
            confidence=response.confidence, note=note,
            results=[self._format_search_snippet(result) for result in response.results],
        )

    def _empty_project_note(self, project: str, fallback: str) -> str:
        canonical = self._normalize_project_name(self._canonical_project_name(project))
        names = {
            self._normalize_project_name(name): name
            for name in (self._canonical_project_name(item)
                         for item in self.keyword_index.project_names(self._index_collections()))
            if name
        }
        if canonical in names:
            return fallback
        closest = sorted(names, key=lambda name: (-SequenceMatcher(None, canonical, name).ratio(), name))[:3]
        suggestions = ", ".join(names[name] for name in closest)
        # Keep the no-results note to one sentence.
        if suggestions:
            return f"No stored notes match project {project[:160]!r} (closest projects: {suggestions})."
        return f"No stored notes match project {project[:160]!r}."

    @staticmethod
    def memory_card_body(text: str, metadata: dict) -> str:
        """Return the body and why from a stored memory-card document."""
        if not text.startswith("Project: "):
            return text
        _, separator, body = text.partition("\nBody: ")
        if not separator:
            _, separator, body = text.partition("\nWhy: ")
            if not separator:
                return text
            body = "Why: " + body
        source = " ".join(
            str(metadata[key]) for key in ("source_conversation", "source_date") if metadata.get(key)
        )
        if source and body.endswith("\nSource: " + source):
            body = body.removesuffix("\nSource: " + source)
        return body

    def _snippet_reference(self, result: SearchResult, chunk_id: str | None = None) -> tuple[str, str, int, int]:
        meta = result.metadata or {}
        collection = result.collection
        file_path = str(meta.get("file_path") or meta.get("source_file") or meta.get("archive_path") or "")
        start = int(meta.get("start_line") or meta.get("line_start") or 0)
        end = int(meta.get("end_line") or meta.get("line_end") or start)
        ref = f"{file_path}:{start}-{end}" if file_path and start > 0 else file_path
        if collection == self.config.memory_cards_collection:
            card_id = meta.get("card_id") or meta.get("memory_card_id")
            if card_id:
                ref = f"memory://{card_id}"
        elif collection == self.config.discoveries_collection and meta.get("discovery_id"):
            ref = f"discovery://{meta['discovery_id']}"
        elif collection in self._small_index_collections() and meta.get("record_id") and meta.get("record_type"):
            ref = f"semantic://{meta['record_type']}/{meta['record_id']}"
        chunk_id = chunk_id or result.chunk_id
        if not ref and chunk_id:
            ref = f"chunk://{collection}/{chunk_id}"
        return ref, file_path, start, end

    def _format_search_snippet(self, result: SearchResult) -> SearchSnippet:
        meta = result.metadata or {}
        collection = result.collection
        ref, file_path, start, end = self._snippet_reference(result)
        preview = result.content
        notes = collection in self._small_index_collections()
        if collection == self.config.memory_cards_collection:
            preview = self.memory_card_body(preview, meta)
        title = str(meta.get("title") or (file_path and Path(file_path).name)
                    or next((line.strip() for line in preview.splitlines() if line.strip()), "")[:100]
                    or collection)
        preview_limit = 2000 if notes else 700
        return SearchSnippet(
            title=title,
            project=str(meta.get("project") or meta.get("project_name") or meta.get("frontmatter_project") or ""),
            collection=collection, date=str(meta.get("source_date") or meta.get("created_at")
                                            or meta.get("timestamp") or meta.get("date") or "")[:10],
            status=str(meta.get("status") or "active"),
            similarity=round(result.similarity, 3) if result.similarity is not None else None,
            matched_terms=result.matched_terms, ref=ref, truncated=len(preview) > preview_limit,
            text_preview=preview[:preview_limit],
            score=round(result.score, 4), trust=str(meta.get("trust_level") or "T4"),
            file_path=file_path, start_line=start, end_line=end,
        )

    def get_knowledge_context(
        self, file_path: str, start_line: int = 1, line_count: int = 80, *, surface: str = "cli"
    ) -> dict:
        """Read a small line window directly from the local filesystem."""
        self._write_query_log("context", surface, file_path, start_line, line_count)
        note = self._read_note_context(file_path)
        if note is not None:
            return note
        ref_match = re.fullmatch(r"(.*):(\d+)-(\d+)", file_path)
        if ref_match:
            file_path, first, last = ref_match.groups()
            start_line, line_count = int(first), max(1, int(last) - int(first) + 1)

        resolved_path = self._resolve_context_path(file_path)
        if not resolved_path:
            raise FileNotFoundError(f"File not found: {file_path}")

        start = max(1, int(start_line))
        count = max(1, int(line_count))

        with open(resolved_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        total_lines = len(lines)
        if total_lines == 0:
            return {
                "file_path": str(resolved_path),
                "start_line": start,
                "end_line": start,
                "line_count": 0,
                "content": "",
            }

        safe_start = min(start, total_lines)
        safe_end = min(total_lines, safe_start + count - 1)
        content = "".join(lines[safe_start - 1 : safe_end])

        return {
            "file_path": str(resolved_path),
            "start_line": safe_start,
            "end_line": safe_end,
            "line_count": (safe_end - safe_start + 1),
            "content": content,
        }

    def _read_note_context(self, ref: str) -> dict | None:
        if ref.startswith("memory://"):
            card = self.memory_registry.get_card(ref.removeprefix("memory://"))
            if not card:
                raise FileNotFoundError(f"Memory card not found: {ref}")
            content = card.to_embedding_text()
        elif ref.startswith("discovery://"):
            note = self.discovery_manager.get(ref.removeprefix("discovery://"))
            if not note:
                raise FileNotFoundError(f"Discovery not found: {ref}")
            content = note.content
        elif ref.startswith(("semantic://", "chunk://")):
            kind, _, remainder = ref.partition("://")
            label, _, record_id = remainder.partition("/")
            types = {"fact": self.config.facts_collection, "runbook": self.config.runbooks_collection,
                     "project_overview": self.config.project_overviews_collection}
            collection = types.get(label) if kind == "semantic" else label
            if not record_id or collection not in self._index_collections():
                raise FileNotFoundError(f"Knowledge reference not found: {ref}")
            chunk_id = f"semantic_{label}_{record_id}" if kind == "semantic" else record_id
            if self._collection_is_keyword_only(collection):
                content = self.keyword_index.get_content(collection, chunk_id)
            else:
                data = self.store.get(collection, ids=[chunk_id])
                content = data["documents"][0] if data.get("ids") else None
            if content is None:
                raise FileNotFoundError(f"Knowledge reference not found: {ref}")
        else:
            return None
        lines = 1 if ref.startswith("memory://") else max(1, len(content.splitlines()))
        return {"file_path": ref, "start_line": 1, "end_line": lines,
                "line_count": lines, "content": content}

    def _resolve_context_path(self, file_path: str) -> Optional[Path]:
        """Resolve relative file paths from indexed metadata to real files."""
        if not file_path:
            return None

        raw = Path(os.path.expanduser(file_path))
        candidates: list[Path] = []

        if raw.is_absolute():
            candidates.append(raw)
        else:
            candidates.append(Path.cwd() / raw)
            if self.config.obsidian_vault_path:
                candidates.append(Path(self.config.obsidian_vault_path) / raw)
            for project in self.config.project_paths:
                proj_path = project.get("path")
                if proj_path:
                    candidates.append(Path(proj_path) / raw)

        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except Exception:
                continue
            if resolved.exists() and resolved.is_file():
                return resolved
        return None

    # === INGESTION ===

    def ingest_obsidian_vault(self, full_reindex: bool = False) -> IngestResult:
        """Ingest entire Obsidian vault.

        If full_reindex=False: only process files whose hash has changed (incremental).
        If full_reindex=True: wipe docs collection and re-ingest everything.

        Steps:
        1. If full_reindex, clear the docs collection
        2. Get existing file hashes from store
        3. Parse vault with ObsidianParser
        4. Skip chunks whose source_file hash hasn't changed
        5. For changed files: delete old chunks, embed new chunks, store
        6. Return IngestResult with stats

        Args:
            full_reindex: If True, clear collection and re-index everything

        Returns:
            IngestResult with statistics about the ingestion
        """
        if not self._documents_enabled():
            logger.info("Skipping Obsidian vault ingestion because documents are disabled")
            return IngestResult(
                files_processed=0,
                files_skipped=0,
                chunks_created=0,
                errors=[],
                duration_seconds=0
            )

        if not self.obsidian_parser:
            return IngestResult(
                files_processed=0,
                files_skipped=0,
                chunks_created=0,
                errors=["No Obsidian vault path configured"],
                duration_seconds=0
            )

        start = time.time()
        collection = self.config.docs_collection

        logger.info(f"Starting Obsidian vault ingestion (full_reindex={full_reindex})")
        keyword_only = self._collection_is_keyword_only(collection)

        if full_reindex:
            logger.info(f"Clearing collection '{collection}' for full reindex")
            if not keyword_only:
                self.store.clear_collection(collection)
            self.keyword_index.clear_collection(collection)
            existing_hashes = {}
        else:
            existing_hashes = {} if keyword_only else self.store.get_file_hashes(collection)
            logger.info(f"Incremental ingestion: {len(existing_hashes)} files already indexed")

        # Stream vault files one-by-one to avoid building all chunks in memory.
        vault_files: list[str] = []
        for root, dirs, files in os.walk(self.obsidian_parser.vault_path):
            root_path = Path(root)
            dirs[:] = [
                d
                for d in dirs
                if not self.obsidian_parser._should_ignore(root_path / d)  # noqa: SLF001
            ]
            for file_name in files:
                file_path = root_path / file_name
                if file_path.suffix.lower() not in self.config.obsidian_extensions:
                    continue
                if self.obsidian_parser._should_ignore(file_path):  # noqa: SLF001
                    continue
                vault_files.append(str(file_path))

        logger.info("Vault scan: discovered %s markdown files", len(vault_files))

        files_processed = 0
        files_skipped = 0
        chunks_created = 0
        errors = []

        for idx, abs_file_path in enumerate(vault_files, start=1):
            logger.info("Vault file %s/%s: parsing %s", idx, len(vault_files), abs_file_path)
            file_chunk_list = self.obsidian_parser.parse_file(abs_file_path)
            if not file_chunk_list:
                files_skipped += 1
                if idx % 25 == 0:
                    logger.info(
                        "Vault ingest progress: %s/%s files handled, %s chunks created",
                        idx,
                        len(vault_files),
                        chunks_created,
                    )
                continue

            file_path = file_chunk_list[0].file_path
            file_hash = file_chunk_list[0].content_hash

            # Skip unchanged files
            if file_path in existing_hashes and existing_hashes[file_path] == file_hash:
                files_skipped += 1
                if idx % 25 == 0:
                    logger.info(
                        "Vault ingest progress: %s/%s files handled, %s chunks created",
                        idx,
                        len(vault_files),
                        chunks_created,
                    )
                continue

            try:
                result = self._store_chunk_list(
                    collection,
                    file_chunk_list,
                    existing_hashes=existing_hashes,
                )
                logger.info(
                    "Vault file %s/%s: stored %s chunks for %s",
                    idx,
                    len(vault_files),
                    result.chunks_created,
                    file_path,
                )

                files_processed += result.files_processed
                files_skipped += result.files_skipped
                chunks_created += result.chunks_created
                errors.extend(result.errors)
                logger.debug(f"Indexed {file_path}: {len(file_chunk_list)} chunks")
                if idx % 25 == 0:
                    logger.info(
                        "Vault ingest progress: %s/%s files handled, %s chunks created",
                        idx,
                        len(vault_files),
                        chunks_created,
                    )
            except Exception as e:
                error_msg = f"Error processing {file_path}: {e}"
                errors.append(error_msg)
                logger.error(error_msg)

        duration = time.time() - start
        result = IngestResult(
            files_processed=files_processed,
            files_skipped=files_skipped,
            chunks_created=chunks_created,
            errors=errors,
            duration_seconds=round(duration, 2)
        )
        logger.info(f"Vault ingestion complete: {result}")
        return result

    def ingest_project_batch(
        self,
        project_path: str,
        project_name: str,
        *,
        state: dict[str, Any] | None = None,
        full_reindex: bool = False,
        max_files: int | None = None,
        max_chunks: int | None = None,
        time_budget_seconds: int | None = None,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Ingest a bounded resumable slice of a mixed markdown/code project."""
        start = time.time()
        root = Path(project_path)

        if not root.is_dir():
            return {
                "status": "done",
                "phase": "done",
                "markdown_index": 0,
                "code_index": 0,
                "markdown_total": 0,
                "code_total": 0,
                "files_processed": 0,
                "files_skipped": 0,
                "chunks_created": 0,
                "errors": [f"Not a directory: {project_path}"],
                "duration_seconds": 0,
            }

        scanned = self._scan_project_files(project_path, project_name)
        markdown_files = scanned["markdown"]
        code_files = scanned["code"]
        logger.info(
            "Starting project batch ingest: %s (%s markdown, %s code, full_reindex=%s)",
            project_name,
            len(markdown_files),
            len(code_files),
            full_reindex,
        )

        markdown_total = len(markdown_files)
        code_total = len(code_files)
        state = state or {}
        phase = str(state.get("phase", "markdown"))
        markdown_index = min(max(0, int(state.get("markdown_index", 0) or 0)), markdown_total)
        code_index = min(max(0, int(state.get("code_index", 0) or 0)), code_total)

        if not markdown_files and phase == "markdown":
            phase = "code"
        if phase not in {"markdown", "code", "done"}:
            phase = "markdown" if markdown_files else "code"
        if phase == "done" and (markdown_index < markdown_total or code_index < code_total):
            phase = "markdown" if markdown_index < markdown_total else "code"

        errors: list[str] = []
        files_processed = 0
        files_skipped = 0
        chunks_created = 0
        files_handled = 0

        if full_reindex:
            try:
                self.store.delete(self.config.code_collection, where={"project_name": project_name})
                self.keyword_index.delete_by_project(self.config.code_collection, project_name)
            except Exception as exc:
                errors.append(f"Failed to clear code chunks for {project_name}: {exc}")

            if self.obsidian_parser:
                for file_path in markdown_files:
                    stored_path = self._project_markdown_store_path(file_path)
                    try:
                        if not self._collection_is_keyword_only(self.config.docs_collection):
                            self.store.delete_by_file_path(self.config.docs_collection, stored_path)
                        self.keyword_index.delete_by_file_path(self.config.docs_collection, stored_path)
                    except Exception as exc:
                        errors.append(f"Failed to clear markdown chunks for {stored_path}: {exc}")

            existing_doc_hashes: dict[str, str] = {}
            existing_code_hashes: dict[str, str] = {}
        else:
            existing_doc_hashes = None
            existing_code_hashes = None

        def budget_exhausted() -> bool:
            if files_handled == 0:
                return False
            if max_files is not None and files_handled >= max_files:
                return True
            if max_chunks is not None and chunks_created >= max_chunks:
                return True
            if time_budget_seconds is not None and (time.time() - start) >= time_budget_seconds:
                return True
            return False

        def snapshot(current_phase: str) -> dict[str, Any]:
            return {
                "phase": current_phase,
                "markdown_index": markdown_index,
                "code_index": code_index,
                "markdown_total": markdown_total,
                "code_total": code_total,
                "files_processed": files_processed,
                "files_skipped": files_skipped,
                "chunks_created": chunks_created,
                "errors": list(errors),
                "duration_seconds": round(time.time() - start, 2),
            }

        def emit_progress(current_phase: str) -> None:
            if progress_callback is not None:
                progress_callback(snapshot(current_phase))

        if phase == "markdown" and markdown_files and not self.obsidian_parser:
            errors.append("No Obsidian parser configured for project markdown ingestion")
            files_skipped += len(markdown_files) - markdown_index
            files_handled += max(0, len(markdown_files) - markdown_index)
            markdown_index = len(markdown_files)
            phase = "code"

        while phase == "markdown" and markdown_index < len(markdown_files):
            file_path = markdown_files[markdown_index]
            try:
                stored_path = self._project_markdown_store_path(file_path)
                file_hash = compute_file_hash(file_path)
                existing_hash = (
                    existing_doc_hashes.get(stored_path)
                    if existing_doc_hashes is not None
                    else self._get_existing_file_hash(self.config.docs_collection, stored_path)
                )
                if existing_hash == file_hash:
                    files_skipped += 1
                else:
                    chunks = self.obsidian_parser.parse_file(file_path) if self.obsidian_parser else []
                    self._apply_project_name(chunks, project_name)
                    result = self._store_chunk_list(
                        self.config.docs_collection,
                        chunks,
                        existing_hashes=existing_doc_hashes,
                    )
                    files_processed += result.files_processed
                    files_skipped += result.files_skipped
                    chunks_created += result.chunks_created
                    errors.extend(result.errors)
                logger.info(
                    "Project markdown progress (%s): %s/%s files handled",
                    project_name,
                    markdown_index + 1,
                    len(markdown_files),
                )
            except Exception as exc:
                error_msg = f"Error processing markdown {file_path}: {exc}"
                errors.append(error_msg)
                logger.error(error_msg)

            markdown_index += 1
            files_handled += 1
            emit_progress("markdown" if markdown_index < len(markdown_files) else "code")
            if budget_exhausted():
                result = snapshot("markdown" if markdown_index < len(markdown_files) else "code")
                result["status"] = "partial"
                return result

        phase = "code"

        while phase == "code" and code_index < len(code_files):
            file_path = code_files[code_index]
            try:
                file_hash = compute_file_hash(file_path)
                existing_hash = (
                    existing_code_hashes.get(file_path)
                    if existing_code_hashes is not None
                    else self._get_existing_file_hash(self.config.code_collection, file_path)
                )
                if existing_hash == file_hash:
                    files_skipped += 1
                else:
                    chunks = self.code_parser.parse_file(file_path, project_name)
                    result = self._store_chunk_list(
                        self.config.code_collection,
                        chunks,
                        existing_hashes=existing_code_hashes,
                    )
                    files_processed += result.files_processed
                    files_skipped += result.files_skipped
                    chunks_created += result.chunks_created
                    errors.extend(result.errors)
                logger.info(
                    "Project code progress (%s): %s/%s files handled",
                    project_name,
                    code_index + 1,
                    len(code_files),
                )
            except Exception as exc:
                error_msg = f"Error processing code {file_path}: {exc}"
                errors.append(error_msg)
                logger.error(error_msg)

            code_index += 1
            files_handled += 1
            emit_progress("code")
            if budget_exhausted():
                result = snapshot("code")
                result["status"] = "partial"
                return result

        result = snapshot("done")
        result["status"] = "done"
        return result

    def ingest_project(self, project_path: str, project_name: str, full_reindex: bool = False) -> IngestResult:
        """Ingest a project directory, handling both markdown and code files."""
        if not self._documents_enabled():
            from knowledgeforge.ingestion.code_reconcile import reconcile_project

            start = time.monotonic()
            root = Path(project_path).expanduser().resolve()
            project = next(
                (entry for entry in self.config.project_paths
                 if Path(entry["path"]).expanduser().resolve() == root),
                None,
            )
            if project is None:
                return IngestResult(
                    files_processed=0, files_skipped=0, chunks_created=0,
                    errors=[f"Configured project not found: {project_path}"], duration_seconds=0,
                )
            try:
                result = reconcile_project(
                    self, project, max_files=sys.maxsize, deadline=float("inf"),
                    force=full_reindex,
                )
            except Exception as exc:
                return IngestResult(
                    files_processed=0, files_skipped=0, chunks_created=0, errors=[str(exc)],
                    duration_seconds=time.monotonic() - start,
                )
            return IngestResult(
                files_processed=result["handled"], files_skipped=0, chunks_created=result["written"],
                duration_seconds=time.monotonic() - start,
            )

        result = self.ingest_project_batch(
            project_path,
            project_name,
            state={"phase": "markdown", "markdown_index": 0, "code_index": 0},
            full_reindex=full_reindex,
            max_files=None,
            max_chunks=None,
            time_budget_seconds=None,
        )
        ingest_result = IngestResult(
            files_processed=result["files_processed"],
            files_skipped=result["files_skipped"],
            chunks_created=result["chunks_created"],
            errors=result["errors"],
            duration_seconds=result["duration_seconds"],
        )
        logger.info("Project ingestion complete: %s", ingest_result)
        return ingest_result

    def _ingest_code_project(self, project_path: str, project_name: str, full_reindex: bool = False) -> IngestResult:
        """Ingest only code files from a project directory (internal).

        This is the original code-only ingestion logic, now used as the code
        phase of the unified ingest_project() method.

        Args:
            project_path: Absolute path to project directory
            project_name: Name of the project
            full_reindex: If True, clear this project's data and re-index

        Returns:
            IngestResult with statistics about the ingestion
        """
        start = time.time()
        collection = self.config.code_collection

        logger.info(f"Starting code ingestion: {project_name} (full_reindex={full_reindex})")

        if full_reindex:
            # Only clear chunks for this specific project
            logger.info(f"Clearing project '{project_name}' from collection '{collection}'")
            try:
                self.store.delete(collection, where={"project_name": project_name})
                self.keyword_index.delete_by_project(collection, project_name)
            except Exception as e:
                logger.warning(f"Failed to delete project chunks: {e}")
            existing_hashes = {}
        else:
            all_hashes = self.store.get_file_hashes(collection)
            existing_hashes = all_hashes  # Filter will happen during comparison
            logger.info(f"Incremental ingestion: {len(all_hashes)} total files already indexed")

        chunks = self.code_parser.parse_project(project_path, project_name)

        file_chunks = {}
        for chunk in chunks:
            file_chunks.setdefault(chunk.file_path, []).append(chunk)

        files_processed = 0
        files_skipped = 0
        chunks_created = 0
        errors = []

        for file_path, file_chunk_list in file_chunks.items():
            file_hash = file_chunk_list[0].content_hash

            if file_path in existing_hashes and existing_hashes[file_path] == file_hash:
                files_skipped += 1
                continue

            try:
                if file_path in existing_hashes:
                    self.store.delete_by_file_path(collection, file_path)
                    self.keyword_index.delete_by_file_path(collection, file_path)

                contents = [c.content for c in file_chunk_list]
                embeddings = self._embed_for_ingest(contents)
                ids = [c.chunk_id for c in file_chunk_list]
                metadatas = [c.to_metadata() for c in file_chunk_list]

                self.store.add(collection, ids, contents, embeddings, metadatas)
                self.keyword_index.upsert_chunks(collection, ids, contents, metadatas)

                files_processed += 1
                chunks_created += len(file_chunk_list)
                logger.debug(f"Indexed {file_path}: {len(file_chunk_list)} chunks")
                if (files_processed + files_skipped) % 25 == 0:
                    logger.info(
                        "Code ingest progress (%s): %s/%s files handled, %s chunks created",
                        project_name,
                        (files_processed + files_skipped),
                        len(file_chunks),
                        chunks_created,
                    )
            except Exception as e:
                error_msg = f"Error processing {file_path}: {e}"
                errors.append(error_msg)
                logger.error(error_msg)

        duration = time.time() - start
        result = IngestResult(
            files_processed=files_processed,
            files_skipped=files_skipped,
            chunks_created=chunks_created,
            errors=errors,
            duration_seconds=round(duration, 2)
        )
        logger.info(f"Code ingestion complete: {result}")
        return result

    def ingest_file(
        self,
        file_path: str,
        collection: str = "auto",
        project_name: str = "",
    ) -> IngestResult:
        """Ingest a single file. Auto-detect collection based on extension and path.

        Args:
            file_path: Absolute path to file
            collection: Collection name or "auto" to auto-detect
            project_name: Optional configured project name to attach to metadata

        Returns:
            IngestResult with statistics
        """
        start = time.time()
        path = Path(file_path)
        detected_project_name, project_root = self._project_for_file_path(path)
        if not project_name:
            project_name = detected_project_name
        suffix = path.suffix.lower()
        obsidian_exts = {ext.lower() for ext in self.config.obsidian_extensions}
        code_exts = {ext.lower() for ext in self.config.code_extensions}

        logger.info(f"Ingesting single file: {file_path} (collection={collection})")

        if (
            not self._documents_enabled()
            and (collection == self.config.docs_collection or (collection == "auto" and suffix in obsidian_exts))
        ):
            logger.info("Skipping document ingest because documents are disabled: %s", file_path)
            return IngestResult(
                files_processed=0,
                files_skipped=1,
                chunks_created=0,
                errors=[],
                duration_seconds=round(time.time() - start, 2),
            )

        if project_name and project_root:
            override = self.config.get_project_ingest_override(project_name)
            ignore_patterns = list(self.config.ignore_patterns) + list(override.ignore_patterns)
            if self._should_ignore_project_path(path, project_root, ignore_patterns):
                logger.info(f"Skipping ignored file: {file_path}")
                return IngestResult(
                    files_processed=0,
                    files_skipped=1,
                    chunks_created=0,
                    errors=[],
                    duration_seconds=0
                )
            if override.skip_markdown and suffix in obsidian_exts:
                logger.info(f"Skipping markdown file due to project override: {file_path}")
                return IngestResult(
                    files_processed=0,
                    files_skipped=1,
                    chunks_created=0,
                    errors=[],
                    duration_seconds=0
                )
            if override.skip_code and suffix in code_exts:
                logger.info(f"Skipping code file due to project override: {file_path}")
                return IngestResult(
                    files_processed=0,
                    files_skipped=1,
                    chunks_created=0,
                    errors=[],
                    duration_seconds=0
                )

        if collection == "auto":
            if suffix in obsidian_exts:
                collection = self.config.docs_collection
            elif suffix in code_exts:
                collection = self.config.code_collection
            else:
                error_msg = f"Unsupported file type: {path.suffix}"
                logger.error(error_msg)
                return IngestResult(
                    files_processed=0,
                    files_skipped=0,
                    chunks_created=0,
                    errors=[error_msg],
                    duration_seconds=0
                )

        if collection == self.config.code_collection:
            from knowledgeforge.ingestion.code_reconcile import replace_code_file
            from knowledgeforge.ingestion.path_rules import is_tracked_project_file

            resolved = path.resolve()
            if (not detected_project_name or project_root is None or resolved != path.absolute()
                    or suffix not in code_exts):
                return IngestResult(files_processed=0, files_skipped=1, chunks_created=0, duration_seconds=0)
            override = self.config.get_project_ingest_override(detected_project_name)
            ignores = [*self.config.ignore_patterns, *override.ignore_patterns]
            test_patterns = self.config.get_code_test_patterns(detected_project_name)
            if (override.skip_code or self._should_ignore_project_path(resolved, project_root, ignores)
                    or is_excluded_code_test(resolved, project_root, test_patterns)):
                return IngestResult(files_processed=0, files_skipped=1, chunks_created=0, duration_seconds=0)
            try:
                if not is_tracked_project_file(resolved, project_root):
                    return IngestResult(files_processed=0, files_skipped=1, chunks_created=0, duration_seconds=0)
                canonical_path = str(resolved)
                indexed_hash = self.keyword_index.get_file_hash(collection, canonical_path)
                if indexed_hash == compute_file_hash(canonical_path):
                    return IngestResult(files_processed=0, files_skipped=1, chunks_created=0, duration_seconds=0)
                count = replace_code_file(self, canonical_path, detected_project_name)
                return IngestResult(files_processed=bool(count), files_skipped=not count, chunks_created=count, duration_seconds=time.time() - start)
            except Exception as exc:
                logger.warning("Failed to reconcile code file %s: %s", path, exc)
                return IngestResult(files_processed=0, files_skipped=0, chunks_created=0, errors=[str(exc)], duration_seconds=time.time() - start)

        try:
            if collection == self.config.docs_collection:
                if not self.obsidian_parser:
                    return IngestResult(
                        files_processed=0,
                        files_skipped=0,
                        chunks_created=0,
                        errors=["No Obsidian parser configured"],
                        duration_seconds=0
                    )
                chunks = self.obsidian_parser.parse_file(str(path))
                self._apply_project_name(chunks, project_name)
            else:
                code_project_name = project_name or path.parent.name
                chunks = self.code_parser.parse_file(str(path), code_project_name)

            if not chunks:
                logger.warning(f"No chunks generated for {file_path}")
                return IngestResult(
                    files_processed=0,
                    files_skipped=1,
                    chunks_created=0,
                    errors=[],
                    duration_seconds=0
                )

            contents = [c.content for c in chunks]
            embeddings = self._embed_for_ingest(contents)

            # Delete old and insert new
            self.store.delete_by_file_path(collection, chunks[0].file_path)
            self.keyword_index.delete_by_file_path(collection, chunks[0].file_path)

            ids = [c.chunk_id for c in chunks]
            metadatas = [c.to_metadata() for c in chunks]

            self.store.add(collection, ids, contents, embeddings, metadatas)
            self.keyword_index.upsert_chunks(collection, ids, contents, metadatas)

            duration = time.time() - start
            logger.info(f"File ingestion complete: {len(chunks)} chunks in {duration:.2f}s")
            return IngestResult(
                files_processed=1,
                files_skipped=0,
                chunks_created=len(chunks),
                errors=[],
                duration_seconds=round(duration, 2)
            )
        except Exception as e:
            duration = time.time() - start
            error_msg = f"Failed to ingest {file_path}: {e}"
            logger.error(error_msg)
            return IngestResult(
                files_processed=0,
                files_skipped=0,
                chunks_created=0,
                errors=[error_msg],
                duration_seconds=round(duration, 2)
            )

    # === DISCOVERIES (proxies to DiscoveryManager) ===

    def store_discovery(
        self,
        content: str,
        context: str = "",
        project: str = "",
        category: str = "gotcha",
        severity: str = "important",
        source_agent: str = "unknown",
        source_session: str = "",
        related_files: list[str] = None
    ) -> Discovery:
        """Store a new discovery with automatic deduplication.

        Args:
            content: Main discovery content
            context: Additional context
            project: Project name
            category: Discovery category (bugfix|gotcha|performance|etc)
            severity: Severity level (critical|important|nice-to-know)
            source_agent: Agent that created the discovery
            source_session: Session ID
            related_files: List of related file paths

        Returns:
            Discovery object (newly created or merged with existing)
        """
        project = self._canonical_project_name(project) or project
        discovery = Discovery(
            content=content,
            context=context,
            project=project,
            category=category,
            severity=severity,
            source_agent=source_agent,
            source_session=source_session,
            related_files=related_files or []
        )
        stored = self.discovery_manager.create(discovery)
        if self.ob1_bridge and self.ob1_bridge.is_configured():
            try:
                self.ob1_bridge.push_discovery_to_ob1(stored)
            except Exception as exc:
                logger.warning("OB1 auto-ingest failed for discovery %s: %s", stored.discovery_id[:8], exc)
        return stored

    def get_discoveries(
        self,
        project: str = None,
        unconfirmed_only: bool = False,
        category: str = None
    ) -> list[Discovery]:
        """Get discoveries with optional filters.

        Args:
            project: Filter by project
            unconfirmed_only: Only return unconfirmed discoveries
            category: Filter by category

        Returns:
            List of Discovery objects
        """
        return self.discovery_manager.list(project, unconfirmed_only, category)

    def confirm_discovery(self, discovery_id: str) -> Discovery:
        """Confirm a discovery and optionally promote to Obsidian.

        Args:
            discovery_id: Discovery ID to confirm

        Returns:
            Updated Discovery object
        """
        discovery = self.discovery_manager.confirm(discovery_id)
        if self.config.auto_promote_confirmed and self.discovery_promoter and discovery:
            try:
                self.discovery_promoter.promote(discovery)
                discovery.promoted_to_obsidian = True
                logger.info(f"Auto-promoted discovery {discovery_id[:8]}... to Obsidian")
            except Exception as e:
                logger.warning(f"Auto-promote failed for {discovery_id}: {e}")
        return discovery

    def reject_discovery(self, discovery_id: str) -> bool:
        """Reject and delete a discovery.

        Args:
            discovery_id: Discovery ID to reject

        Returns:
            True if deleted successfully
        """
        return self.discovery_manager.reject(discovery_id)

    def promote_discoveries_to_obsidian(self) -> int:
        """Promote all confirmed, un-promoted discoveries to Obsidian vault.

        Returns:
            Number of discoveries promoted
        """
        if not self.discovery_promoter:
            logger.warning("No Obsidian vault configured, cannot promote discoveries")
            return 0

        discoveries = self.discovery_manager.list(unconfirmed_only=False)
        to_promote = [d for d in discoveries if d.confirmed and not d.promoted_to_obsidian]

        if not to_promote:
            logger.info("No discoveries to promote")
            return 0

        paths = self.discovery_promoter.promote_all_confirmed(to_promote)
        logger.info(f"Promoted {len(paths)} discoveries to Obsidian")
        return len(paths)

    # === MANAGEMENT ===

    def list_projects(self) -> list[ProjectInfo]:
        """List all indexed/configured projects with health-oriented stats."""
        projects = []

        # Obsidian vault
        if self._documents_enabled() and self.config.obsidian_vault_path:
            stats = self.keyword_index.stats(self.config.docs_collection)
            doc_count = stats["chunk_count"]
            status = "indexed" if doc_count > 0 else "registered"
            projects.append(ProjectInfo(
                name=Path(self.config.obsidian_vault_path).name,
                path=self.config.obsidian_vault_path,
                type="obsidian",
                total_chunks=doc_count,
                last_indexed="",
                file_count=stats["file_count"],
                status=status,
                error_count=0,
            ))

        # Code projects
        for proj in self.config.project_paths:
            proj_name = proj.get("name", Path(proj["path"]).name)
            try:
                stats = self.keyword_index.stats(self.config.code_collection, proj_name)
                chunk_count = stats["chunk_count"]
                file_count = stats["file_count"]
                last_indexed = ""
                status = "indexed" if chunk_count > 0 else "registered"
                error_count = 0
            except Exception as e:
                logger.warning(f"Failed to get stats for project {proj_name}: {e}")
                chunk_count = 0
                file_count = 0
                last_indexed = ""
                status = "error"
                error_count = 1

            projects.append(ProjectInfo(
                name=proj_name,
                path=proj["path"],
                type="code",
                total_chunks=chunk_count,
                last_indexed=last_indexed,
                file_count=file_count,
                status=status,
                error_count=error_count,
            ))

        logger.info(f"Listed {len(projects)} projects")
        return projects

    def ingest_registered_project(self, project_name: str, full_reindex: bool = False) -> IngestResult:
        """Ingest a configured project by name."""
        for proj in self.config.project_paths:
            candidate_name = proj.get("name", Path(proj["path"]).name)
            if candidate_name == project_name:
                return self.ingest_project(proj["path"], candidate_name, full_reindex=full_reindex)

        return IngestResult(
            files_processed=0,
            files_skipped=0,
            chunks_created=0,
            errors=[f"Configured project not found: {project_name}"],
            duration_seconds=0,
        )

    def get_stats(self) -> dict:
        """Get system-wide stats."""
        stats = {
            "collections": {},
            "total_chunks": 0,
        }

        collections = [
            self.config.code_collection,
            self.config.discoveries_collection,
            self.config.conversations_collection,
            self.config.facts_collection,
            self.config.runbooks_collection,
            self.config.project_overviews_collection,
            self.config.memory_cards_collection,
        ]
        if self._documents_enabled():
            collections.insert(0, self.config.docs_collection)

        for col in collections:
            try:
                count = self.keyword_index.count(col)
                stats["collections"][col] = count
                stats["total_chunks"] += count
            except Exception as e:
                logger.warning(f"Failed to count collection {col}: {e}")
                stats["collections"][col] = 0

        try:
            stats["collection_parity"] = self.get_index_parity()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Could not read index parity: %s", exc)
            stats["collection_parity"] = {}

        stats["embedding_provider"] = self.embedder._resolved_provider()
        stats["embedding_model"] = self.embedder.model_name
        stats["embedding_dimension"] = getattr(self.embedder, "_dimension", None)
        stats["data_dir"] = self.config.data_dir
        stats["memory_registry_path"] = self.config.memory_registry_path
        stats["memory_registry_cards"] = self.memory_registry.count()
        stats["obsidian_vault_configured"] = self._documents_enabled() and bool(self.config.obsidian_vault_path)
        stats["code_projects_configured"] = len(self.config.project_paths)

        logger.debug(f"System stats: {stats}")
        return stats

    def get_project_context(self, project: str, *, surface: str = "cli") -> str:
        """Summarize indexed documentation, code, memory and discoveries."""
        # Search for project overview content
        docs = None
        if getattr(self.config, "documents_enabled", True):
            docs = self.search(query=f"{project} architecture overview", project=project,
                                collections=[self.config.docs_collection], surface=surface, tool="get_project_context", n_results=3)
        code = self.search(query=f"{project} main entry point", project=project,
                            collections=[self.config.code_collection], surface=surface, tool="get_project_context", n_results=3)
        memory = self.search_memory_cards(query=f"{project} decisions constraints failed attempts", project=project, max_results=5, surface=surface, tool="get_project_context")
        discoveries = self.get_discoveries(project=project)

        lines = [f"# Project Context: {project}\n"]

        if docs is not None:
            lines.append("## Documentation")
            for r in docs.results:
                source = r.metadata.get("file_path") or r.metadata.get("source_file", "?")
                lines.append(f"- [{source}] {r.content[:200]}")

        lines.append("\n## Code")
        for r in code.results:
            source = r.metadata.get("file_path") or r.metadata.get("source_file", "?")
            symbol = r.metadata.get("symbol_name", "")
            lines.append(f"- [{source}] {symbol}: {r.content[:150]}")

        lines.append("\n## Structured Memory")
        for r in memory.results:
            meta = r.metadata or {}
            lines.append(
                f"- [{meta.get('type', '?')}] {meta.get('title', '')} "
                f"(status={meta.get('status', '?')}, truth={meta.get('current_truth', False)})"
            )

        lines.append(f"\n## Discoveries ({len(discoveries)} total)")
        for d in discoveries[:5]:
            status = "✓" if d.confirmed else "?"
            lines.append(f"- [{status}] [{d.category}] {d.content[:100]}")

        return "\n".join(lines)

    def import_ob1_thoughts(
        self, supabase_url: str, supabase_key: str, access_key: str = "",
        limit: int = 50, since: str = "", type_filter: str = "",
    ) -> dict:
        """Fetch OB1 thoughts and index them as documents."""
        bridge = OB1Bridge(supabase_url, supabase_key, access_key)

        thoughts = bridge.fetch_ob1_thoughts(
            limit=limit,
            since=since or None,
            type_filter=type_filter or None,
        )

        if not thoughts:
            return {"imported": 0, "message": "No thoughts found"}

        # Convert thoughts to chunks and store
        chunks = []
        for thought in thoughts:
            fingerprint = bridge._content_fingerprint(thought.get("content", ""))
            metadata = thought.get("metadata", {})
            topics = metadata.get("topics", [])
            project = (
                topics[0]
                if isinstance(topics, list) and topics
                else "ob1"
            )
            chunk = Chunk(
                chunk_id=f"ob1_thought_{thought['id']}_0",
                content=thought["content"],
                file_path=f"ob1://thoughts/{thought['id']}",
                content_hash=fingerprint,
                chunk_index=0,
                chunk_type="thought",
                trust_level="T3",
                project_name=project,
                created_at=thought.get("created_at", datetime.now(timezone.utc).isoformat()),
                updated_at=thought.get("updated_at", datetime.now(timezone.utc).isoformat()),
            )
            chunks.append(chunk)

        if not self._documents_enabled():
            return {
                "imported": 0,
                "skipped": len(chunks),
                "reason": "documents_disabled",
                "thought_ids": [t["id"] for t in thoughts],
            }

        # Store in documents collection
        self._store_chunk_list(self.config.docs_collection, chunks)
        return {"imported": len(chunks), "thought_ids": [t["id"] for t in thoughts]}

    def export_discoveries_to_ob1(
        self, supabase_url: str, supabase_key: str, access_key: str = "",
        skip_unconfirmed: bool = True, project: str = "", limit: int = 50,
    ) -> dict:
        """Export discoveries with the supplied OB1 bridge credentials."""
        bridge = OB1Bridge(supabase_url, supabase_key, access_key)

        discoveries = self.get_discoveries(
            project=project or None,
            unconfirmed_only=False,
        )

        return bridge.export_discoveries_to_ob1(
            discoveries,
            skip_unconfirmed=skip_unconfirmed,
        )



    def get_project_audit(self) -> dict:
        """Return a health/audit summary for configured projects."""
        projects = self.list_projects()
        indexed = [p for p in projects if p.type == "code" and p.total_chunks > 0]
        registered = [p for p in projects if p.type == "code" and p.total_chunks == 0 and p.status == "registered"]
        errored = [p for p in projects if p.status == "error"]

        next_unindexed = registered[0].name if registered else ""

        return {
            "summary": {
                "total_projects": len(projects),
                "code_projects": len([p for p in projects if p.type == "code"]),
                "indexed_code_projects": len(indexed),
                "registered_unindexed_code_projects": len(registered),
                "errored_projects": len(errored),
                "next_unindexed_project": next_unindexed,
            },
            "projects": [p.model_dump() for p in projects],
        }

    def clear_collection(self, collection: str) -> bool:
        """Wipe a collection completely."""
        logger.warning(f"Clearing collection '{collection}' - all data will be deleted!")
        try:
            self.store.clear_collection(collection)
            self.keyword_index.clear_collection(collection)
            logger.info(f"Successfully cleared collection '{collection}'")
            return True
        except Exception as e:
            logger.error(f"Failed to clear collection '{collection}': {e}")
            return False

    # === STRUCTURED MEMORY CARDS ===

    def store_memory_card(self, card: MemoryCard) -> MemoryCard:
        """Store an extracted atomic memory card in SQLite, ChromaDB, and FTS."""
        card.project = self._canonical_project_name(card.project) or card.project
        stored = self.memory_registry.upsert_card(card)
        collection = self.config.memory_cards_collection
        chroma_id = f"memory_{stored.card_id}"
        content = stored.to_embedding_text()
        metadata = stored.to_metadata()
        embedding = self._embed_for_ingest([content])[0]

        existing = self.store.get(collection, ids=[chroma_id])
        if existing.get("ids"):
            self.store.update(
                collection=collection,
                ids=[chroma_id],
                documents=[content],
                embeddings=[embedding],
                metadatas=[metadata],
            )
        else:
            self.store.add(
                collection=collection,
                ids=[chroma_id],
                documents=[content],
                embeddings=[embedding],
                metadatas=[metadata],
            )
        self.keyword_index.upsert_chunks(collection, [chroma_id], [content], [metadata])
        if self.ob1_bridge and self.ob1_bridge.is_configured():
            try:
                self.ob1_bridge.push_memory_card_to_ob1(stored)
            except Exception as exc:
                logger.warning("OB1 auto-ingest failed for memory card %s: %s", stored.card_id[:8], exc)
        return stored

    def list_memory_cards(
        self,
        project: str | None = None,
        memory_type: str | None = None,
        status: str | None = None,
        current_truth: bool | None = None,
        limit: int = 100,
    ) -> list[MemoryCard]:
        """List structured memory cards from the SQLite registry."""
        project = self._canonical_project_name(project)
        return self.memory_registry.list_cards(
            project=project,
            memory_type=memory_type,
            status=status,
            current_truth=current_truth,
            limit=limit,
        )

    def search_memory_cards(
        self,
        query: str,
        project: str | None = None,
        memory_type: str | None = None,
        max_results: int = 8,
        min_score_threshold: float = 0.25,
        *,
        surface: str = "cli",
        tool: str = "search_memory_cards",
    ) -> SearchResponse:
        """Search extracted memory cards only."""
        return self.search(
            query=query,
            project=project,
            category=memory_type,
            max_results=max_results,
            min_score_threshold=min_score_threshold,
            surface=surface,
            tool=tool,
            collections=[self.config.memory_cards_collection],
        )

    def update_memory_card_status(
        self,
        card_id: str,
        status: str,
        current_truth: bool | None = None,
    ) -> MemoryCard | None:
        """Update memory card lifecycle state and sync Chroma metadata."""
        card = self.memory_registry.update_status(card_id, status, current_truth)
        if not card:
            return None
        return self.store_memory_card(card)

    def get_memory_audit(self) -> dict:
        """Return structured memory card counts by status/type/project."""
        audit = self.memory_registry.audit()
        audit["collection"] = self.config.memory_cards_collection
        audit["registry_path"] = self.config.memory_registry_path
        return audit

    def import_memory_cards(self, cards: list[MemoryCard]) -> list[MemoryCard]:
        """Store a batch of normalized memory cards."""
        stored: list[MemoryCard] = []
        for card in cards:
            stored.append(self.store_memory_card(card))
        return stored

    def answer_memory_cards(
        self,
        question: str,
        project: str | None = None,
        memory_type: str | None = None,
        status: str | None = None,
        current_truth: bool | None = None,
        max_cards: int = 5,
        scan_limit: int | None = None,
        use_model: bool = True,
    ) -> MemoryCardAnswer:
        """Review all matching memory cards and return a synthesized answer.

        The returned cards are intentionally limited for tool callers, but the
        findings are generated from the full scanned candidate set.
        """
        question = (question or "").strip()
        max_cards = max(1, min(int(max_cards or 5), 25))
        configured_scan_limit = int(getattr(self.config, "memory_answer_scan_limit", 1000) or 1000)
        effective_scan_limit = max(
            1,
            min(int(scan_limit or configured_scan_limit), 2000),
        )

        canonical_project = self._canonical_project_name(project)
        cards = self.memory_registry.list_cards(
            project=canonical_project,
            memory_type=memory_type,
            status=status,
            current_truth=current_truth,
            limit=effective_scan_limit,
        )
        scores = self._rank_memory_cards_for_question(question, cards)
        filters = {
            "project": canonical_project or "",
            "memory_type": memory_type or "",
            "status": status or "",
            "current_truth": current_truth,
            "max_cards": max_cards,
        }
        coverage = self._memory_card_answer_coverage(cards)

        if not cards:
            return MemoryCardAnswer(
                question=question,
                answer="No matching memory cards were found for the supplied filters.",
                findings=[],
                selected_cards=[],
                considered_count=0,
                returned_count=0,
                scan_limit=effective_scan_limit,
                scan_limit_reached=False,
                model_status="not_applicable",
                filters=filters,
                coverage=coverage,
            )

        if not use_model:
            return self._fallback_memory_card_answer(
                question=question,
                cards=cards,
                scores=scores,
                max_cards=max_cards,
                scan_limit=effective_scan_limit,
                model_status="model_disabled",
                filters=filters,
                coverage=coverage,
            )

        model_config = self._memory_answer_model_config()
        if not model_config:
            return self._fallback_memory_card_answer(
                question=question,
                cards=cards,
                scores=scores,
                max_cards=max_cards,
                scan_limit=effective_scan_limit,
                model_status="model_unconfigured",
                filters=filters,
                coverage=coverage,
            )

        try:
            return self._model_memory_card_answer(
                question=question,
                cards=cards,
                scores=scores,
                max_cards=max_cards,
                scan_limit=effective_scan_limit,
                model_config=model_config,
                filters=filters,
                coverage=coverage,
            )
        except Exception as exc:
            logger.warning("Memory-card answer model failed: %s", exc)
            coverage = dict(coverage)
            coverage["model_error"] = str(exc)[:300]
            return self._fallback_memory_card_answer(
                question=question,
                cards=cards,
                scores=scores,
                max_cards=max_cards,
                scan_limit=effective_scan_limit,
                model_status="model_error",
                model_used=str(model_config.get("model", "")),
                filters=filters,
                coverage=coverage,
            )

    def _model_memory_card_answer(
        self,
        *,
        question: str,
        cards: list[MemoryCard],
        scores: dict[str, float],
        max_cards: int,
        scan_limit: int,
        model_config: dict[str, str],
        filters: dict,
        coverage: dict,
    ) -> MemoryCardAnswer:
        batch_size = max(
            1,
            min(int(getattr(self.config, "memory_answer_batch_size", 25) or 25), 100),
        )
        all_card_ids = {card.card_id for card in cards}
        batches = [
            cards[index:index + batch_size]
            for index in range(0, len(cards), batch_size)
        ]
        batch_results: list[dict[str, Any]] = []

        for batch_index, batch in enumerate(batches, start=1):
            batch_payload = {
                "question": question,
                "filters": filters,
                "batch": batch_index,
                "batch_count": len(batches),
                "cards": [
                    self._memory_card_brief(card, scores.get(card.card_id, 0.0))
                    for card in batch
                ],
            }
            batch_data = self._call_memory_answer_model(
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a KnowledgeForge memory analyst. Review every supplied "
                            "memory card in this batch against the user's question. Use only "
                            "the supplied cards. Return strict JSON with keys: "
                            "batch_summary, findings, relevant_card_ids. Findings must be "
                            "objects with claim, confidence, supporting_card_ids, and "
                            "conflicting_card_ids."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(batch_payload, ensure_ascii=True),
                    },
                ],
                model_config=model_config,
            )
            allowed_batch_ids = {card.card_id for card in batch}
            batch_results.append(
                {
                    "batch": batch_index,
                    "batch_summary": str(batch_data.get("batch_summary") or "")[:1200],
                    "findings": [
                        finding.model_dump()
                        for finding in self._memory_findings_from_model(
                            batch_data.get("findings"), allowed_batch_ids
                        )
                    ],
                    "relevant_card_ids": self._memory_selected_ids_from_model(
                        batch_data, allowed_batch_ids
                    )[: max_cards * 3],
                }
            )

        candidate_ids: list[str] = []
        for result in batch_results:
            candidate_ids.extend(result.get("relevant_card_ids", []))
            for finding in result.get("findings", []):
                candidate_ids.extend(finding.get("supporting_card_ids", []))
                candidate_ids.extend(finding.get("conflicting_card_ids", []))
        candidate_ids = self._unique_valid_ids(candidate_ids, all_card_ids)
        if not candidate_ids:
            candidate_ids = [card_id for card_id, _score in self._sorted_memory_scores(scores)]

        candidate_cards = {
            card.card_id: self._memory_card_brief(card, scores.get(card.card_id, 0.0))
            for card in cards
            if card.card_id in set(candidate_ids[: max(max_cards * 6, 20)])
        }
        final_payload = {
            "question": question,
            "filters": filters,
            "considered_count": len(cards),
            "max_cards_to_return": max_cards,
            "batch_results": batch_results,
            "candidate_cards_for_selection": list(candidate_cards.values()),
        }
        final_data = self._call_memory_answer_model(
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Synthesize a final answer from these batch-level memory-card "
                        "reviews. Use only supplied findings and card IDs. Return strict "
                        "JSON with keys: answer, findings, selected_card_ids. Every "
                        "finding must cite supporting_card_ids, and conflicting_card_ids "
                        "when applicable. selected_card_ids must contain at most the "
                        "requested number of card IDs."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(final_payload, ensure_ascii=True),
                },
            ],
            model_config=model_config,
        )
        findings = self._memory_findings_from_model(
            final_data.get("findings"), all_card_ids
        )
        selected_ids = self._memory_selected_ids_from_model(final_data, all_card_ids)
        if not selected_ids:
            selected_ids = candidate_ids

        selections = self._build_memory_card_selections(
            cards=cards,
            scores=scores,
            selected_ids=selected_ids,
            max_cards=max_cards,
            default_reason="Selected by model synthesis as relevant to the question.",
        )
        answer = str(final_data.get("answer") or "").strip()
        if not answer:
            answer = self._deterministic_memory_answer_text(
                cards, selections, "Model returned no answer text."
            )
        if not findings:
            findings = self._fallback_memory_findings(cards, selections)

        coverage = dict(coverage)
        coverage["model_batches"] = len(batches)
        coverage["model_batch_size"] = batch_size

        return MemoryCardAnswer(
            question=question,
            answer=answer,
            findings=findings,
            selected_cards=selections,
            considered_count=len(cards),
            returned_count=len(selections),
            scan_limit=scan_limit,
            scan_limit_reached=len(cards) >= scan_limit,
            model_used=str(model_config.get("model", "")),
            model_status="model_used",
            filters=filters,
            coverage=coverage,
        )

    def _fallback_memory_card_answer(
        self,
        *,
        question: str,
        cards: list[MemoryCard],
        scores: dict[str, float],
        max_cards: int,
        scan_limit: int,
        model_status: str,
        filters: dict,
        coverage: dict,
        model_used: str = "",
    ) -> MemoryCardAnswer:
        selected_ids = [card_id for card_id, _score in self._sorted_memory_scores(scores)]
        selections = self._build_memory_card_selections(
            cards=cards,
            scores=scores,
            selected_ids=selected_ids,
            max_cards=max_cards,
            default_reason="Selected by deterministic question overlap and recency.",
        )
        answer = self._deterministic_memory_answer_text(cards, selections, model_status)
        findings = self._fallback_memory_findings(cards, selections)
        return MemoryCardAnswer(
            question=question,
            answer=answer,
            findings=findings,
            selected_cards=selections,
            considered_count=len(cards),
            returned_count=len(selections),
            scan_limit=scan_limit,
            scan_limit_reached=len(cards) >= scan_limit,
            model_used=model_used,
            model_status=model_status,
            filters=filters,
            coverage=coverage,
        )

    def _memory_answer_model_config(self) -> dict[str, str] | None:
        provider = str(getattr(self.config, "memory_answer_provider", "auto") or "auto").lower().strip()
        if provider in {"none", "off", "disabled", "false"}:
            return None

        explicit_key = (
            getattr(self.config, "memory_answer_api_key", "")
            or os.getenv("MEMORY_ANSWER_API_KEY", "")
        )
        explicit_base = str(getattr(self.config, "memory_answer_api_base", "") or "").rstrip("/")
        configured_model = str(getattr(self.config, "memory_answer_model", "") or "").strip()

        if provider == "auto":
            if explicit_base:
                provider = "custom"
            elif getattr(self.config, "openrouter_api_key", "") or os.getenv("OPENROUTER_API_KEY", ""):
                provider = "openrouter"
            elif getattr(self.config, "openai_api_key", "") or os.getenv("OPENAI_API_KEY", ""):
                provider = "openai"
            elif explicit_key:
                provider = "openrouter"
            else:
                return None

        if provider == "openrouter":
            api_key = explicit_key or getattr(self.config, "openrouter_api_key", "") or os.getenv("OPENROUTER_API_KEY", "")
            api_base = explicit_base or "https://openrouter.ai/api/v1"
            model = configured_model or "openai/gpt-4o-mini"
        elif provider == "openai":
            api_key = explicit_key or getattr(self.config, "openai_api_key", "") or os.getenv("OPENAI_API_KEY", "")
            api_base = explicit_base or "https://api.openai.com/v1"
            model = (configured_model or "gpt-4o-mini").removeprefix("openai/")
        elif provider == "custom":
            api_key = explicit_key
            api_base = explicit_base
            model = configured_model
        else:
            raise RuntimeError(f"Unsupported memory answer provider: {provider}")

        if not api_key or not api_base or not model:
            return None
        return {
            "provider": provider,
            "api_key": api_key,
            "api_base": api_base,
            "model": model,
        }

    def _call_memory_answer_model(
        self,
        *,
        messages: list[dict[str, str]],
        model_config: dict[str, str],
    ) -> dict:
        api_base = model_config["api_base"].rstrip("/")
        payload = {
            "model": model_config["model"],
            "messages": messages,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        headers = {
            "Authorization": f"Bearer {model_config['api_key']}",
            "Content-Type": "application/json",
        }
        if model_config.get("provider") == "openrouter":
            headers["X-Title"] = "KnowledgeForge"

        response = httpx.post(
            f"{api_base}/chat/completions",
            headers=headers,
            json=payload,
            timeout=90,
        )
        if response.status_code >= 400 and "response_format" in payload:
            payload.pop("response_format", None)
            response = httpx.post(
                f"{api_base}/chat/completions",
                headers=headers,
                json=payload,
                timeout=90,
            )
        if response.status_code >= 400:
            raise RuntimeError(
                f"memory answer model failed: {response.status_code} {response.text[:500]}"
            )

        data = response.json()
        raw = data.get("choices", [{}])[0].get("message", {}).get("content", "{}")
        return self._parse_memory_model_json(raw)

    @staticmethod
    def _parse_memory_model_json(raw: str) -> dict:
        text = str(raw or "{}").strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start == -1 or end == -1 or end <= start:
                raise
            parsed = json.loads(text[start:end + 1])
        return parsed if isinstance(parsed, dict) else {}

    def _memory_card_brief(self, card: MemoryCard, score: float) -> dict:
        return {
            "card_id": card.card_id,
            "type": card.type,
            "project": card.project,
            "title": card.title,
            "body": card.body[:1200],
            "why": card.why[:600],
            "status": card.status,
            "confidence": card.confidence,
            "current_truth": card.current_truth,
            "needs_repo_confirmation": card.needs_repo_confirmation,
            "source_date": card.source_date,
            "tags": card.tags,
            "score": round(score, 4),
        }

    @staticmethod
    def _memory_card_answer_coverage(cards: list[MemoryCard]) -> dict:
        return {
            "status_counts": dict(Counter(card.status for card in cards)),
            "type_counts": dict(Counter(card.type for card in cards)),
            "project_counts": dict(Counter(card.project for card in cards)),
            "current_truth_count": sum(1 for card in cards if card.current_truth),
            "needs_repo_confirmation_count": sum(
                1 for card in cards if card.needs_repo_confirmation
            ),
        }

    def _rank_memory_cards_for_question(
        self,
        question: str,
        cards: list[MemoryCard],
    ) -> dict[str, float]:
        tokens = self._memory_answer_tokens(question)
        scores: dict[str, float] = {}
        total_cards = max(1, len(cards))
        for index, card in enumerate(cards):
            recency_score = (total_cards - index) / total_cards
            if not tokens:
                scores[card.card_id] = round(recency_score, 4)
                continue

            weighted_text = " ".join(
                [
                    (card.title + " ") * 4,
                    (" ".join(card.tags) + " ") * 3,
                    (card.type + " ") * 2,
                    card.body,
                    card.why,
                    card.status,
                    "current truth" if card.current_truth else "",
                ]
            )
            card_tokens = self._memory_answer_tokens(weighted_text)
            overlap = len(tokens & card_tokens)
            density = overlap / max(1, len(tokens))
            score = density
            if card.current_truth:
                score += 0.08
            if card.confidence == "high":
                score += 0.04
            elif card.confidence == "low":
                score -= 0.02
            score += recency_score * 0.05
            scores[card.card_id] = round(max(0.0, score), 4)
        return scores

    @staticmethod
    def _memory_answer_tokens(text: str) -> set[str]:
        stopwords = {
            "a", "an", "and", "are", "as", "at", "be", "but", "by", "can",
            "for", "from", "has", "have", "how", "i", "if", "in", "is",
            "it", "its", "of", "on", "or", "so", "that", "the", "to",
            "was", "what", "when", "where", "who", "why", "with",
        }
        return {
            token
            for token in re.findall(r"[a-z0-9][a-z0-9_-]*", str(text).casefold())
            if token not in stopwords and len(token) > 1
        }

    @staticmethod
    def _sorted_memory_scores(scores: dict[str, float]) -> list[tuple[str, float]]:
        return sorted(scores.items(), key=lambda item: item[1], reverse=True)

    @staticmethod
    def _unique_valid_ids(ids: list[Any], allowed_ids: set[str]) -> list[str]:
        selected: list[str] = []
        seen: set[str] = set()
        for raw_id in ids:
            card_id = str(raw_id or "").strip()
            if not card_id or card_id not in allowed_ids or card_id in seen:
                continue
            selected.append(card_id)
            seen.add(card_id)
        return selected

    def _memory_selected_ids_from_model(
        self,
        data: dict,
        allowed_ids: set[str],
    ) -> list[str]:
        raw_ids: list[Any] = []
        for key in ("selected_card_ids", "relevant_card_ids", "supporting_card_ids"):
            value = data.get(key)
            if isinstance(value, list):
                raw_ids.extend(value)
        selected_cards = data.get("selected_cards")
        if isinstance(selected_cards, list):
            for item in selected_cards:
                if isinstance(item, dict):
                    raw_ids.append(item.get("card_id"))
                else:
                    raw_ids.append(item)
        return self._unique_valid_ids(raw_ids, allowed_ids)

    def _memory_findings_from_model(
        self,
        raw_findings: Any,
        allowed_ids: set[str],
    ) -> list[MemoryCardFinding]:
        if not isinstance(raw_findings, list):
            return []
        findings: list[MemoryCardFinding] = []
        for raw in raw_findings:
            if not isinstance(raw, dict):
                continue
            claim = str(raw.get("claim") or "").strip()
            if not claim:
                continue
            confidence = str(raw.get("confidence") or "medium").strip().lower()
            if confidence not in {"high", "medium", "low"}:
                confidence = "medium"
            findings.append(
                MemoryCardFinding(
                    claim=claim[:1200],
                    confidence=confidence,
                    supporting_card_ids=self._unique_valid_ids(
                        raw.get("supporting_card_ids") or [], allowed_ids
                    ),
                    conflicting_card_ids=self._unique_valid_ids(
                        raw.get("conflicting_card_ids") or [], allowed_ids
                    ),
                )
            )
        return findings[:12]

    def _build_memory_card_selections(
        self,
        *,
        cards: list[MemoryCard],
        scores: dict[str, float],
        selected_ids: list[str],
        max_cards: int,
        default_reason: str,
    ) -> list[MemoryCardAnswerSelection]:
        cards_by_id = {card.card_id: card for card in cards}
        ordered_ids = self._unique_valid_ids(selected_ids, set(cards_by_id))
        for card_id, _score in self._sorted_memory_scores(scores):
            if len(ordered_ids) >= max_cards:
                break
            if card_id not in ordered_ids:
                ordered_ids.append(card_id)

        selections: list[MemoryCardAnswerSelection] = []
        for card_id in ordered_ids[:max_cards]:
            card = cards_by_id[card_id]
            selections.append(
                MemoryCardAnswerSelection(
                    card=card,
                    score=round(scores.get(card_id, 0.0), 4),
                    reason_selected=default_reason,
                )
            )
        return selections

    @staticmethod
    def _fallback_memory_findings(
        cards: list[MemoryCard],
        selections: list[MemoryCardAnswerSelection],
    ) -> list[MemoryCardFinding]:
        selected_ids = [selection.card.card_id for selection in selections]
        findings = [
            MemoryCardFinding(
                claim=f"Found {len(cards)} matching memory cards for the supplied filters.",
                confidence="high",
                supporting_card_ids=selected_ids[:3],
            )
        ]
        current_truth_count = sum(1 for card in cards if card.current_truth)
        if current_truth_count:
            findings.append(
                MemoryCardFinding(
                    claim=f"{current_truth_count} matching cards are marked as current truth.",
                    confidence="medium",
                    supporting_card_ids=[
                        card.card_id for card in cards if card.current_truth
                    ][:3],
                )
            )
        status_counts = Counter(card.status for card in cards)
        if status_counts:
            status_text = ", ".join(
                f"{status}: {count}" for status, count in status_counts.most_common(5)
            )
            findings.append(
                MemoryCardFinding(
                    claim=f"Lifecycle status mix among matching cards: {status_text}.",
                    confidence="medium",
                    supporting_card_ids=selected_ids[:3],
                )
            )
        return findings

    @staticmethod
    def _deterministic_memory_answer_text(
        cards: list[MemoryCard],
        selections: list[MemoryCardAnswerSelection],
        model_status: str,
    ) -> str:
        prefix = {
            "model_disabled": "Model synthesis was disabled",
            "model_unconfigured": "No answer model is configured",
            "model_error": "The configured answer model failed",
        }.get(model_status, model_status)
        selected_titles = "; ".join(
            f"{selection.card.title} ({selection.card.card_id})"
            for selection in selections[:5]
        )
        if selected_titles:
            return (
                f"{prefix}; returning deterministic memory-card review. "
                f"Considered {len(cards)} matching cards and selected: {selected_titles}."
            )
        return f"{prefix}; considered {len(cards)} matching cards."

    def store_semantic_record(self, record: SemanticRecord) -> SemanticRecord:
        """Store a curated semantic record in the appropriate semantic collection."""
        record.project = self._canonical_project_name(record.project) or record.project
        collection_map = {
            "fact": self.config.facts_collection,
            "runbook": self.config.runbooks_collection,
            "project_overview": self.config.project_overviews_collection,
        }
        collection = collection_map.get(record.record_type)
        if not collection:
            raise RuntimeError(f"Unsupported semantic record type: {record.record_type}")

        embedding = self.embedder.embed_query(record.content)
        chroma_id = f"semantic_{record.record_type}_{record.record_id}"
        self.store.add(
            collection=collection,
            ids=[chroma_id],
            documents=[record.content],
            embeddings=[embedding],
            metadatas=[record.to_metadata()]
        )
        self.keyword_index.upsert_chunks(collection, [chroma_id], [record.content], [record.to_metadata()])
        if self.ob1_bridge and self.ob1_bridge.is_configured():
            try:
                self.ob1_bridge.push_semantic_record_to_ob1(record)
            except Exception as exc:
                logger.warning("OB1 auto-ingest failed for semantic record %s: %s", record.record_id[:8], exc)
        return record

    def promote_discovery_to_semantic(self, discovery_id: str, record_type: str, title: str = "") -> SemanticRecord:
        """Promote a confirmed discovery into a semantic record."""
        discovery = self.discovery_manager.get(discovery_id)
        if not discovery:
            raise RuntimeError(f"Discovery not found: {discovery_id}")
        if not discovery.confirmed:
            raise RuntimeError("Only confirmed discoveries can be promoted to semantic memory")

        semantic_title = title or discovery.content.splitlines()[0][:120] or discovery.category
        record = SemanticRecord(
            title=semantic_title,
            content=discovery.content,
            project=discovery.project,
            record_type=record_type,
            tags=[discovery.category, discovery.severity],
            source_agent=discovery.source_agent,
            source_session=discovery.source_session,
            source_discovery_id=discovery.discovery_id,
            trust_level="T2",
            status="active",
            reviewed_at=discovery.confirmed_at or discovery.reviewed_at,
            confidence=max(discovery.confidence, 0.9),
        )
        stored = self.store_semantic_record(record)

        discovery.status = "active"
        discovery.trust_level = "T2"
        discovery.promoted_semantic_record_id = stored.record_id
        discovery.promoted_semantic_record_type = stored.record_type
        discovery.updated_at = datetime.now(timezone.utc).isoformat()
        self.discovery_manager.update(
            discovery.discovery_id,
            {
                "trust_level": discovery.trust_level,
                "status": discovery.status,
                "promoted_semantic_record_id": discovery.promoted_semantic_record_id,
                "promoted_semantic_record_type": discovery.promoted_semantic_record_type,
                "updated_at": discovery.updated_at,
            },
        )

        return stored

    def list_semantic_records(
        self,
        record_type: str | None = None,
        project: str | None = None,
        status: str = "active",
        limit: int = 100,
    ) -> list[SemanticRecord]:
        """List semantic records across semantic collections."""
        project = self._canonical_project_name(project)
        collection_map = {
            "fact": self.config.facts_collection,
            "runbook": self.config.runbooks_collection,
            "project_overview": self.config.project_overviews_collection,
        }
        collections = [collection_map[record_type]] if record_type in collection_map else list(collection_map.values())

        results: list[SemanticRecord] = []
        for collection in collections:
            where = {"status": status}
            data = self.store.get(collection, where=where, limit=limit)
            for i, _ in enumerate(data.get("ids", [])):
                content = data["documents"][i]
                metadata = data["metadatas"][i]
                if project and not self._metadata_matches_project(metadata, project):
                    continue
                results.append(SemanticRecord.from_metadata(metadata, content))
        return results

    def update_semantic_record_status(self, record_id: str, record_type: str, status: str, superseded_by: str = "") -> bool:
        """Archive or supersede a semantic record by record id/type."""
        collection_map = {
            "fact": self.config.facts_collection,
            "runbook": self.config.runbooks_collection,
            "project_overview": self.config.project_overviews_collection,
        }
        collection = collection_map.get(record_type)
        if not collection:
            raise RuntimeError(f"Unsupported semantic record type: {record_type}")

        chroma_id = f"semantic_{record_type}_{record_id}"
        data = self.store.get(collection, ids=[chroma_id])
        if not data.get("ids"):
            return False

        content = data["documents"][0]
        metadata = data["metadatas"][0]
        record = SemanticRecord.from_metadata(metadata, content)
        record.status = status
        record.superseded_by = superseded_by
        record.updated_at = datetime.now(timezone.utc).isoformat()
        self.store.update(collection, ids=[chroma_id], metadatas=[record.to_metadata()])
        self.keyword_index.upsert_chunks(collection, [chroma_id], [content], [record.to_metadata()])
        return True

    def mark_semantic_reviewed(self, record_id: str, record_type: str) -> bool:
        """Touch reviewed_at timestamp on a semantic record without changing status."""
        collection_map = {
            "fact": self.config.facts_collection,
            "runbook": self.config.runbooks_collection,
            "project_overview": self.config.project_overviews_collection,
        }
        collection = collection_map.get(record_type)
        if not collection:
            raise RuntimeError(f"Unsupported semantic record type: {record_type}")

        chroma_id = f"semantic_{record_type}_{record_id}"
        data = self.store.get(collection, ids=[chroma_id])
        if not data.get("ids"):
            return False

        metadata = data["metadatas"][0]
        now = datetime.now(timezone.utc).isoformat()
        metadata["reviewed_at"] = now
        metadata["updated_at"] = now
        self.store.update(collection, ids=[chroma_id], metadatas=[metadata])
        self.keyword_index.upsert_chunks(collection, [chroma_id], data["documents"], [metadata])
        return True

    def get_stale_records(self, stale_days: int = 30, project: str | None = None) -> list[SemanticRecord]:
        """Return active semantic records that have never been reviewed or were last reviewed
        more than stale_days ago."""
        active = self.list_semantic_records(status="active", project=project, limit=1000)
        now = datetime.now(timezone.utc)
        stale = []
        for r in active:
            if not r.reviewed_at:
                stale.append(r)
            else:
                try:
                    reviewed = datetime.fromisoformat(r.reviewed_at.replace("Z", "+00:00"))
                    if (now - reviewed).days >= stale_days:
                        stale.append(r)
                except (ValueError, TypeError):
                    stale.append(r)
        return stale

    def replace_semantic_record(
        self,
        old_record_id: str,
        record_type: str,
        new_title: str,
        new_content: str,
        new_project: str = "",
        new_tags: list[str] | None = None,
        new_confidence: float = 0.9,
    ) -> tuple[SemanticRecord, bool]:
        """Create a new semantic record and supersede the old one atomically.

        Returns (new_record, old_superseded_ok).
        """
        # Fetch old record for context
        collection_map = {
            "fact": self.config.facts_collection,
            "runbook": self.config.runbooks_collection,
            "project_overview": self.config.project_overviews_collection,
        }
        collection = collection_map.get(record_type)
        if not collection:
            raise RuntimeError(f"Unsupported semantic record type: {record_type}")

        chroma_id = f"semantic_{record_type}_{old_record_id}"
        data = self.store.get(collection, ids=[chroma_id])
        old_project = new_project
        if data.get("ids"):
            old_meta = data["metadatas"][0]
            old_project = new_project or old_meta.get("project", "")

        new_record = SemanticRecord(
            title=new_title,
            content=new_content,
            project=old_project,
            record_type=record_type,
            tags=new_tags or [],
            trust_level="T2",
            status="active",
            reviewed_at=datetime.now(timezone.utc).isoformat(),
            confidence=new_confidence,
        )
        stored = self.store_semantic_record(new_record)
        superseded_ok = self.update_semantic_record_status(
            old_record_id, record_type, "superseded", stored.record_id
        )
        return stored, superseded_ok

    def search_semantic_records(
        self,
        query: str,
        record_type: str | None = None,
        project: str | None = None,
        max_results: int = 6,
        min_score_threshold: float = 0.35,
        *,
        surface: str = "cli",
        tool: str = "search_semantic_memory",
    ) -> SearchResponse:
        """Search semantic collections only."""
        collection_map = {
            "fact": self.config.facts_collection,
            "runbook": self.config.runbooks_collection,
            "project_overview": self.config.project_overviews_collection,
        }
        collections = [collection_map[record_type]] if record_type in collection_map else [
            self.config.facts_collection,
            self.config.runbooks_collection,
            self.config.project_overviews_collection,
        ]
        return self.search(
            query=query,
            project=project,
            max_results=max_results,
            min_score_threshold=min_score_threshold,
            surface=surface,
            tool=tool,
            collections=collections,
        )

    def get_semantic_audit(self) -> dict:
        """Return a lifecycle-oriented audit summary for semantic memory."""
        active = self.list_semantic_records(status="active", limit=1000)
        archived = self.list_semantic_records(status="archived", limit=1000)
        superseded = self.list_semantic_records(status="superseded", limit=1000)

        by_project: dict[str, int] = {}
        by_type: dict[str, int] = {}
        linkback_count = 0
        stale_without_review = 0
        for record in active + archived + superseded:
            by_project[record.project or "-"] = by_project.get(record.project or "-", 0) + 1
            by_type[record.record_type] = by_type.get(record.record_type, 0) + 1
            if record.source_discovery_id:
                linkback_count += 1
            if not record.reviewed_at:
                stale_without_review += 1

        discoveries = self.get_discoveries()
        promoted_discoveries = [d for d in discoveries if d.promoted_semantic_record_id]
        confirmed_unpromoted = [d for d in discoveries if d.confirmed and not d.promoted_semantic_record_id]
        superseded_without_replacement = [r for r in superseded if not r.superseded_by]

        indexed_projects = [p for p in self.list_projects() if p.type == "code" and p.total_chunks > 0]
        semantic_projects = {r.project for r in active if r.project}
        coverage_gap_projects = [p.name for p in indexed_projects if p.name not in semantic_projects]

        return {
            "summary": {
                "active_records": len(active),
                "archived_records": len(archived),
                "superseded_records": len(superseded),
                "records_with_discovery_linkback": linkback_count,
                "discoveries_with_semantic_linkback": len(promoted_discoveries),
                "records_missing_reviewed_at": stale_without_review,
                "confirmed_discoveries_not_promoted": len(confirmed_unpromoted),
                "coverage_gap_projects": len(coverage_gap_projects),
                "superseded_without_replacement": len(superseded_without_replacement),
            },
            "by_project": by_project,
            "by_type": by_type,
            "coverage_gap_projects": coverage_gap_projects,
            "promotion_candidates": [
                {
                    "discovery_id": d.discovery_id,
                    "project": d.project,
                    "category": d.category,
                    "severity": d.severity,
                    "content_preview": d.content[:160],
                }
                for d in confirmed_unpromoted[:50]
            ],
            "stale_candidates": [
                {
                    "record_id": r.record_id,
                    "record_type": r.record_type,
                    "project": r.project,
                    "title": r.title,
                    "created_at": r.created_at[:10] if r.created_at else "",
                    "reviewed_at": r.reviewed_at[:10] if r.reviewed_at else "never",
                    "age_days": (datetime.now(timezone.utc) - datetime.fromisoformat(
                        r.created_at.replace("Z", "+00:00")
                    )).days if r.created_at else 0,
                }
                for r in active if not r.reviewed_at
            ][:50],
        }

    def suggest_promotions(self, project: str | None = None, limit: int = 20) -> list[dict]:
        """Suggest confirmed discoveries that should likely be promoted."""
        discoveries = self.get_discoveries(project=project)
        candidates = [d for d in discoveries if d.confirmed and not d.promoted_semantic_record_id]
        suggestions = []
        for d in candidates[:limit]:
            suggested_type = "fact"
            if d.category in ["workaround", "config"]:
                suggested_type = "runbook"
            elif d.category in ["pattern", "dependency"]:
                suggested_type = "project_overview"
            title = d.content.splitlines()[0][:120]
            suggestions.append({
                "discovery_id": d.discovery_id,
                "project": d.project,
                "category": d.category,
                "severity": d.severity,
                "suggested_record_type": suggested_type,
                "title": title,
                "content_preview": d.content[:160],
                "promote_command": (
                    f'knowledgeforge semantic promote-discovery "{d.discovery_id}" '
                    f'{suggested_type} --title "{title}"'
                ),
            })
        return suggestions

    def generate_project_overview(
        self, project: str, *, surface: str = "cli", tool: str = "generate_project_overview"
    ) -> SemanticRecord:
        """Generate and store a first-pass project overview from indexed knowledge."""
        docs = None
        if self._documents_enabled():
            docs = self.search(query=f"{project} architecture overview", project=project, collections=[self.config.docs_collection], max_results=3, surface=surface, tool=tool)
        code = self.search(query=f"{project} main entry point architecture", project=project, collections=[self.config.code_collection], max_results=3, surface=surface, tool=tool)
        discoveries = self.get_discoveries(project=project)[:5]

        lines = [f"Project overview for {project}."]
        if docs is not None:
            lines.append("\nDocumentation signals:")
            for r in docs.results:
                source = r.metadata.get("file_path") or r.metadata.get("source_file", "?")
                lines.append(f"- [{source}] {r.content[:180]}")
        lines.append("\nCode signals:")
        for r in code.results:
            source = r.metadata.get("file_path") or r.metadata.get("source_file", "?")
            symbol = r.metadata.get("symbol_name", "")
            lines.append(f"- [{source}] {symbol}: {r.content[:140]}")
        lines.append("\nRecent discoveries:")
        for d in discoveries:
            lines.append(f"- [{d.category}/{d.severity}] {d.content[:140]}")

        record = SemanticRecord(
            title=f"{project} overview",
            content="\n".join(lines),
            project=project,
            record_type="project_overview",
            tags=["overview", "bootstrap"],
            trust_level="T2",
            status="active",
            confidence=0.8,
        )
        return self.store_semantic_record(record)

    def bootstrap_project_semantic_coverage(self, project: str, *, surface: str = "cli") -> dict:
        """Bootstrap semantic coverage for a project with an overview and promotion suggestions."""
        overview = self.generate_project_overview(project, surface=surface, tool="bootstrap_project_semantic_coverage")
        suggestions = self.suggest_promotions(project=project, limit=10)
        return {
            "project": project,
            "overview_record_id": overview.record_id,
            "overview_title": overview.title,
            "suggested_promotions": suggestions,
        }

    # === CONVERSATIONS ===

    def ingest_conversations(
        self,
        source_dirs: list[str] = None,
        enrichment_dir: str = None,
        full_reindex: bool = False
    ) -> IngestResult:
        """Index conversations into ChromaDB 'conversations' collection.

        Scans source directories for JSONL files, parses exchanges,
        generates embeddings, and stores in ChromaDB.

        Args:
            source_dirs: Dirs to scan for JSONL files (defaults to config)
            enrichment_dir: Path to enriched JSON files (Kimi metadata)
            full_reindex: Wipe collection before re-indexing

        Returns:
            IngestResult with statistics
        """
        from knowledgeforge.ingestion.conversations import (
            scan_conversation_dirs, parse_jsonl_file,
            load_enrichment_data, chunk_exchange
        )

        start = time.time()
        collection = self.config.conversations_collection

        if source_dirs is None:
            source_dirs = self.config.conversation_sources

        logger.info(f"Starting conversation ingestion (full_reindex={full_reindex})")

        if full_reindex:
            logger.info(f"Clearing collection '{collection}' for full reindex")
            self.store.clear_collection(collection)
            self.keyword_index.clear_collection(collection)
        else:
            existing_count = self.store.count(collection)
            logger.info(
                "Incremental ingestion: %s existing conversation chunks",
                existing_count if existing_count >= 0 else "unknown",
            )

        # Load enrichment data
        enrich_dir = enrichment_dir or self.config.conversation_enrichment_dir
        enrichment_map = {}
        if enrich_dir:
            enrichment_map = load_enrichment_data(enrich_dir)

        # Scan for JSONL files
        jsonl_files = scan_conversation_dirs(source_dirs)

        files_processed = 0
        files_skipped = 0
        chunks_created = 0
        errors = []

        for fpath in jsonl_files:
            try:
                exchanges = parse_jsonl_file(
                    fpath,
                    enrichment_map=enrichment_map,
                    max_tool_result_chars=self.config.conversation_max_tool_result_chars,
                )

                if not exchanges:
                    files_skipped += 1
                    continue

                # Chunk, embed, and store each exchange
                all_chunks = []
                for ex in exchanges:
                    all_chunks.extend(chunk_exchange(ex))

                if not full_reindex:
                    candidate_ids = [cid for cid, _, _ in all_chunks]
                    existing_ids = self.store.existing_ids(collection, candidate_ids)
                    all_chunks = [
                        (cid, content, meta)
                        for cid, content, meta in all_chunks
                        if cid not in existing_ids
                    ]

                if not all_chunks:
                    files_skipped += 1
                    continue

                # Batch embed and store
                ids = [c[0] for c in all_chunks]
                contents = [c[1] for c in all_chunks]
                metadatas = [c[2] for c in all_chunks]
                embeddings = self._embed_for_ingest(contents)

                self.store.add(collection, ids, contents, embeddings, metadatas)
                self.keyword_index.upsert_chunks(collection, ids, contents, metadatas)

                files_processed += 1
                chunks_created += len(all_chunks)
                logger.debug(f"Indexed {fpath}: {len(all_chunks)} chunks from {len(exchanges)} exchanges")

            except Exception as e:
                error_msg = f"Error processing {fpath}: {e}"
                errors.append(error_msg)
                logger.error(error_msg)

        duration = time.time() - start
        result = IngestResult(
            files_processed=files_processed,
            files_skipped=files_skipped,
            chunks_created=chunks_created,
            errors=errors,
            duration_seconds=round(duration, 2)
        )
        logger.info(f"Conversation ingestion complete: {result}")
        return result

    def search_conversations(
        self,
        query: str,
        project: str = None,
        source_agent: str = None,
        after: str = None,
        before: str = None,
        n_results: int = 10,
        min_score: float = 0.0,
        *,
        surface: str = "cli",
        tool: str = "search_conversations",
    ) -> SearchResponse:
        """Semantic search over conversations collection.

        Args:
            query: Search query text
            project: Filter by project name
            source_agent: Filter by agent type ("claude", "codex", "gemini")
            after: Only include results after this date (YYYY-MM-DD)
            before: Only include results before this date (YYYY-MM-DD)
            n_results: Maximum results to return
            min_score: Minimum similarity score threshold

        Returns:
            SearchResponse with results sorted by relevance
        """
        args = {"project": project, "source_agent": source_agent, "after": after,
                "before": before, "n_results": n_results, "min_score": min_score}
        with self._record_search(query, project, surface, tool, args) as event:
            start_time = time.time()
            collection = self.config.conversations_collection

            event["collections"] = [collection]
            query_embedding = self._search_embedding(query, event)
            if query_embedding is None:
                return self._search_conversations_keywords(
                    query, project, source_agent, after, before, n_results, min_score, event, start_time,
                )


            # Build where filter
            filters = []
            if project:
                filters.append({"project": project})
            if source_agent:
                filters.append({"source_agent": source_agent})
            if after:
                filters.append({"timestamp": {"$gte": after}})
            if before:
                filters.append({"timestamp": {"$lte": before}})

            where = None
            if len(filters) == 1:
                where = filters[0]
            elif len(filters) > 1:
                where = {"$and": filters}

            all_results = []
            details = {}
            try:
                raw = self.store.query(
                    collection=collection,
                    query_embedding=query_embedding,
                    n_results=n_results,
                    where=where,
                )

                if raw["ids"] and raw["ids"][0]:
                    event["n_candidates"] = len(raw["ids"][0])
                    for i in range(len(raw["ids"][0])):
                        distance = raw["distances"][0][i]
                        score = 1.0 - (distance / 2.0)
                        if score >= min_score:
                            result = SearchResult(
                                content=raw["documents"][0][i],
                                score=round(score, 4),
                                metadata=raw["metadatas"][0][i],
                                collection=collection,
                            )
                            all_results.append(result)
                            details[id(result)] = {"chunk_id": raw["ids"][0][i], "cosine": 1.0 - distance}
            except Exception as e:
                event["errors_json"].append({"leg": "vector", "collection": collection,
                                             "type": type(e).__name__})
                logger.warning(f"Error searching conversations: {e}")

            all_results.sort(key=lambda r: r.score, reverse=True)

            returned = all_results[:n_results]
            event["n_returned"] = len(returned)
            event["results_json"] = [
                self._logged_result(rank, result, details[id(result)])
                for rank, result in enumerate(returned, 1)
            ]
            search_time = (time.time() - start_time) * 1000
            logger.info(f"Conversation search: query='{sanitize_text(query)[:50]}...', results={len(all_results)}, time={search_time:.2f}ms")

            return SearchResponse(
                query=query,
                results=returned,
                total_results=len(all_results),
                search_time_ms=round(search_time, 2),
            )

    def _search_conversations_keywords(
        self, query, project, source_agent, after, before, n_results, min_score, event, start_time,
    ) -> SearchResponse:
        collection = self.config.conversations_collection
        filters = {"source_agent": source_agent, "after": after, "before": before}
        try:
            raw = self.keyword_index.search_global(
                query, {collection: filters}, max(n_results, self.config.search_keyword_candidates),
                project=project,
            )
        except Exception as exc:
            event["errors_json"].append({"leg": "keyword", "collection": collection,
                                         "type": type(exc).__name__})
            logger.warning("Conversation keyword search failed: %s", exc)
            raw = []
        event["n_candidates"] = len(raw)
        parameters = self._ranking_parameters(query, event, [collection])
        hits = self._collapse_search_hits(fuse([], self._rankable_hits(raw), parameters), min_score)[:n_results]
        results = [
            SearchResult(content=hit["content"], score=round(hit["score"], 4),
                         metadata=hit["metadata"], collection=collection, chunk_id=hit["chunk_id"],
                         matched_terms=hit["matched_terms"])
            for hit in hits
        ]
        event["n_returned"] = len(results)
        event["results_json"] = [
            self._logged_result(rank, result, detail)
            for rank, (result, detail) in enumerate(zip(results, hits), 1)
        ]
        return SearchResponse(
            query=query, results=results, total_results=len(results),
            search_time_ms=round((time.time() - start_time) * 1000, 2), note=VECTOR_UNAVAILABLE_NOTE,
        )

    def get_conversation(self, session_id: str, start_line: int = None, end_line: int = None) -> str:
        """Read a raw conversation from JSONL archive, formatted as markdown.

        Args:
            session_id: Session UUID to look up
            start_line: Optional starting line (1-indexed)
            end_line: Optional ending line (1-indexed)

        Returns:
            Formatted markdown string of the conversation
        """
        import json as _json

        # Find the JSONL file by session_id
        jsonl_path = self._find_session_file(session_id)
        if not jsonl_path:
            return f"Session {session_id} not found."

        lines = []
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
            for line_num, raw_line in enumerate(f, start=1):
                if start_line and line_num < start_line:
                    continue
                if end_line and line_num > end_line:
                    break
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    data = _json.loads(raw_line)
                except _json.JSONDecodeError:
                    continue

                msg_type = data.get("type", "")
                if msg_type == "user":
                    msg = data.get("message", {})
                    content = msg.get("content", "")
                    if isinstance(content, list):
                        text_parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                        content = "\n".join(text_parts)
                    ts = data.get("timestamp", "")
                    lines.append(f"### User ({ts})\n{content}\n")

                elif msg_type == "assistant":
                    msg = data.get("message", {})
                    content = msg.get("content", [])
                    if isinstance(content, list):
                        text_parts = []
                        for block in content:
                            if isinstance(block, dict):
                                if block.get("type") == "text":
                                    text_parts.append(block.get("text", ""))
                                elif block.get("type") == "tool_use":
                                    text_parts.append(f"*Tool: {block.get('name', '?')}*")
                        content = "\n".join(text_parts)
                    lines.append(f"### Assistant\n{content}\n")

                elif msg_type == "tool_result":
                    result = str(data.get("content", ""))[:500]
                    lines.append(f"*Tool result:* {result}\n")

        if not lines:
            return f"No content found for session {session_id}."

        return f"# Conversation: {session_id}\nSource: {jsonl_path}\n\n" + "\n".join(lines)

    def list_conversation_sessions(
        self,
        project: str = None,
        source_agent: str = None,
        after: str = None,
        before: str = None,
        limit: int = 200,
    ) -> dict:
        """List indexed conversation sessions grouped from exchange records."""
        collection = self.config.conversations_collection

        filters = []
        if project:
            filters.append({"project": project})
        if source_agent:
            filters.append({"source_agent": source_agent})
        if after:
            filters.append({"timestamp": {"$gte": after}})
        if before:
            filters.append({"timestamp": {"$lte": before}})

        where = None
        if len(filters) == 1:
            where = filters[0]
        elif len(filters) > 1:
            where = {"$and": filters}

        try:
            result = self.store.get(collection, where=where)
        except Exception as e:
            logger.warning(f"Failed to list conversation sessions: {e}")
            return {"total_sessions": 0, "sessions": []}

        sessions = {}
        documents = result.get("documents", [])
        metadatas = result.get("metadatas", [])

        for document, meta in zip(documents, metadatas):
            if not meta:
                continue

            session_id = meta.get("session_id")
            if not session_id:
                continue

            timestamp = str(meta.get("timestamp", ""))
            summary_hint = ""
            if isinstance(document, str):
                for line in document.splitlines():
                    if line.startswith("Summary:"):
                        summary_hint = line.replace("Summary:", "", 1).strip()
                        break

            session = sessions.setdefault(
                session_id,
                {
                    "session_id": session_id,
                    "project": meta.get("project", ""),
                    "source_agent": meta.get("source_agent", "unknown"),
                    "exchange_count": 0,
                    "first_timestamp": timestamp,
                    "last_timestamp": timestamp,
                    "archive_path": meta.get("archive_path", ""),
                    "tool_names": set(),
                    "summary_hint": "",
                    "category": meta.get("category", ""),
                    "intent": meta.get("intent", ""),
                },
            )

            session["exchange_count"] += 1

            if timestamp and (not session["first_timestamp"] or timestamp < session["first_timestamp"]):
                session["first_timestamp"] = timestamp
            if timestamp and (not session["last_timestamp"] or timestamp > session["last_timestamp"]):
                session["last_timestamp"] = timestamp

            if not session["summary_hint"] and summary_hint:
                session["summary_hint"] = summary_hint
            if not session["archive_path"] and meta.get("archive_path"):
                session["archive_path"] = meta.get("archive_path", "")
            if not session["category"] and meta.get("category"):
                session["category"] = meta.get("category", "")
            if not session["intent"] and meta.get("intent"):
                session["intent"] = meta.get("intent", "")

            raw_tool_names = str(meta.get("tool_names", "") or "")
            for tool_name in raw_tool_names.split(","):
                cleaned = tool_name.strip()
                if cleaned:
                    session["tool_names"].add(cleaned)

        ordered_sessions = sorted(
            sessions.values(),
            key=lambda item: item.get("last_timestamp", ""),
            reverse=True,
        )

        serialized = []
        for session in ordered_sessions[: max(1, limit)]:
            serialized.append(
                {
                    **session,
                    "tool_names": sorted(session["tool_names"]),
                }
            )

        return {
            "total_sessions": len(ordered_sessions),
            "sessions": serialized,
        }

    def _find_session_file(self, session_id: str) -> Optional[str]:
        """Find a JSONL file by session ID across all conversation sources."""
        import os as _os

        # Check conversation sources
        for source_dir in self.config.conversation_sources:
            if not _os.path.isdir(source_dir):
                continue
            for root, dirs, files in _os.walk(source_dir):
                for fname in files:
                    if session_id in fname and fname.endswith(".jsonl"):
                        return _os.path.join(root, fname)

        # Check archive dir
        archive = self.config.conversation_archive_dir
        if archive and _os.path.isdir(archive):
            for root, dirs, files in _os.walk(archive):
                for fname in files:
                    if session_id in fname and fname.endswith(".jsonl"):
                        return _os.path.join(root, fname)

        return None

    def sync_conversations(self) -> dict:
        """Index new conversation files.

        Returns:
            Stats dict: {indexed, skipped, errors}
        """
        result = self.ingest_conversations()
        return {
            "indexed": result.files_processed,
            "skipped": result.files_skipped,
            "chunks_created": result.chunks_created,
            "errors": result.errors,
            "duration_seconds": result.duration_seconds,
        }

    def get_conversation_stats(self) -> dict:
        """Return conversation-specific stats."""
        collection = self.config.conversations_collection
        try:
            count = self.store.count(collection)
        except Exception:
            count = 0

        stats = {
            "total_exchanges": count,
            "collection": collection,
            "source_dirs": self.config.conversation_sources,
        }

        # Get per-agent and per-project counts
        if count > 0:
            try:
                result = self.store.get(collection)
                agents = {}
                projects = {}
                for meta in result.get("metadatas", []):
                    if meta:
                        agent = meta.get("source_agent", "unknown")
                        proj = meta.get("project", "unknown")
                        agents[agent] = agents.get(agent, 0) + 1
                        projects[proj] = projects.get(proj, 0) + 1
                stats["by_agent"] = agents
                stats["by_project"] = projects
            except Exception as e:
                logger.warning(f"Failed to get conversation breakdown: {e}")

        return stats
