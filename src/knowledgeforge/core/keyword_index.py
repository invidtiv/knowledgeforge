"""SQLite FTS5 keyword index for hybrid semantic+lexical search."""

from __future__ import annotations

import json
import logging
from math import log1p
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

from knowledgeforge.core.project_aliases import alias_metadata_updates

logger = logging.getLogger(__name__)


class KeywordIndex:
    """Persistent BM25-backed keyword index.

    Stores the same chunks indexed in ChromaDB and supports keyword retrieval
    through SQLite FTS5 `bm25()`.
    """

    def __init__(self, db_path: str):
        self.db_path = os.path.expanduser(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._lock:
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.create_function("project_norm", 1, lambda value: str(value or "").strip().casefold(),
                                       deterministic=True)
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._ensure_schema()

    def _ensure_schema(self) -> None:
        conn = self._conn
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS keyword_chunks USING fts5(
                chunk_id UNINDEXED,
                collection UNINDEXED,
                file_path UNINDEXED,
                project_name UNINDEXED,
                language UNINDEXED,
                category UNINDEXED,
                confirmed UNINDEXED,
                frontmatter_tags UNINDEXED,
                content,
                metadata_json UNINDEXED,
                tokenize='unicode61'
            );
            """
        )
        conn.commit()

    def upsert_chunks(
        self,
        collection: str,
        ids: list[str],
        documents: list[str],
        metadatas: list[dict[str, Any]],
        *,
        remove_ids: list[str] | None = None,
    ) -> None:
        if not ids and not remove_ids:
            return

        rows = []
        deletes = [(chunk_id, collection) for chunk_id in (remove_ids or [])]
        for chunk_id, content, metadata in zip(ids, documents, metadatas):
            meta = metadata or {}
            file_path = str(meta.get("file_path") or meta.get("source_file") or "")
            project_name = str(
                meta.get("project_name")
                or meta.get("project")
                or meta.get("frontmatter_project")
                or ""
            )
            language = str(meta.get("language") or "")
            category = str(meta.get("category") or "")
            confirmed = "1" if bool(meta.get("confirmed", False)) else "0"
            frontmatter_tags = str(meta.get("frontmatter_tags") or "")

            if remove_ids is None:
                deletes.append((chunk_id, collection))
            rows.append(
                (
                    chunk_id,
                    collection,
                    file_path,
                    project_name,
                    language,
                    category,
                    confirmed,
                    frontmatter_tags,
                    content,
                    json.dumps(meta, ensure_ascii=True, sort_keys=True),
                )
            )

        with self._lock, self._conn:
            if remove_ids is None:
                self._conn.executemany(
                    "DELETE FROM keyword_chunks WHERE chunk_id = ? AND collection = ?",
                    deletes,
                )
            else:
                ids_to_delete = list(dict.fromkeys(chunk_id for chunk_id, _ in deletes))
                for offset in range(0, len(ids_to_delete), 900):
                    batch = ids_to_delete[offset:offset + 900]
                    placeholders = ", ".join("?" for _ in batch)
                    self._conn.execute(
                        f"DELETE FROM keyword_chunks WHERE collection = ? AND chunk_id IN ({placeholders})",
                        (collection, *batch),
                    )
            self._conn.executemany(
                """
                INSERT INTO keyword_chunks (
                    chunk_id, collection, file_path, project_name, language,
                    category, confirmed, frontmatter_tags, content, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def search(
        self,
        query: str,
        collection: str,
        limit: int = 24,
        filters: dict[str, Any] | None = None,
        *,
        raise_errors: bool = False,
    ) -> list[dict[str, Any]]:
        match_query = self._build_match_query(query)
        if not match_query:
            return []

        where_clauses = ["keyword_chunks MATCH ?", "collection = ?"]
        params: list[Any] = [match_query, collection]

        filter_values = filters or {}
        project_name = filter_values.get("project_name") or filter_values.get("project")
        if project_name:
            where_clauses.append("lower(project_name) = lower(?)")
            params.append(str(project_name))

        language = filter_values.get("language")
        if language:
            where_clauses.append("language = ?")
            params.append(str(language))

        category = filter_values.get("category")
        if category:
            where_clauses.append("category = ?")
            params.append(str(category))

        confirmed = filter_values.get("confirmed")
        if confirmed is True:
            where_clauses.append("confirmed = '1'")

        tags = filter_values.get("tags") or []
        if tags:
            where_clauses.append("frontmatter_tags LIKE ?")
            params.append(f"%{tags[0]}%")

        params.append(max(1, int(limit)))
        sql = f"""
            SELECT chunk_id, collection, file_path, content, metadata_json,
                   bm25(keyword_chunks) AS bm25_score
            FROM keyword_chunks
            WHERE {' AND '.join(where_clauses)}
            ORDER BY bm25_score ASC
            LIMIT ?
        """

        try:
            with self._lock:
                rows = self._conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if raise_errors:
                raise
            logger.warning("Keyword search failed for query=%r: %s", query, exc)
            return []

        results: list[dict[str, Any]] = []
        for row in rows:
            metadata_json = row["metadata_json"] or "{}"
            try:
                metadata = json.loads(metadata_json)
            except json.JSONDecodeError:
                metadata = {}
            results.append(
                {
                    "chunk_id": row["chunk_id"],
                    "collection": row["collection"],
                    "content": row["content"],
                    "metadata": metadata,
                    "bm25_score": float(row["bm25_score"]),
                }
            )
        return results

    def informative_term_weights(self, query_terms: set[str], max_df_fraction: float, max_df_count: int = 470) -> tuple[dict[str, float], float]:
        """Return rare-term weights and the IDF mass of the full query."""
        if not query_terms:
            return {}, 0.0
        tokenized = {term: re.findall(r"[^\W_]+", term) for term in query_terms}
        words = sorted({parts[0] for parts in tokenized.values() if len(parts) == 1})
        with self._lock:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS temp.keyword_vocabulary "
                "USING fts5vocab(main, keyword_chunks, 'row')"
            )
            # FTS5's default columnsize table has one lightweight row per document.
            total = self._conn.execute("SELECT COUNT(*) FROM keyword_chunks_docsize").fetchone()[0]
            occurrences = {}
            if words:
                placeholders = ",".join("?" for _ in words)
                occurrences = dict(self._conn.execute(
                    f"SELECT term, doc FROM temp.keyword_vocabulary WHERE term IN ({placeholders})", words
                ).fetchall())
            max_count = min(max_df_count, max(8, total * max_df_fraction))
            weights = {}
            total_idf = 0.0
            for term, parts in tokenized.items():
                if not parts:
                    continue
                count = occurrences.get(parts[0], 0)
                if len(parts) > 1:
                    # unicode61 splits identifiers at underscores. Count the
                    # indexed phrase, rather than treating its parts as hits.
                    phrase = '"' + " ".join(parts) + '"'
                    count = self._conn.execute(
                        "SELECT COUNT(*) FROM keyword_chunks WHERE keyword_chunks MATCH ?", (phrase,)
                    ).fetchone()[0]
                idf = log1p((total + 1) / (count + 1))
                total_idf += idf
                if count <= max_count:
                    weights[term] = idf
            return weights, total_idf

    def search_global(self, query: str, collection_filters: dict[str, dict], limit: int,
                      *, project: str | None = None) -> list[dict]:
        """Run one FTS ranking across collections with scoped metadata filters."""
        match_query = self._build_match_query(query)
        if not match_query or not collection_filters:
            return []
        marks = ",".join("?" for _ in collection_filters)
        clauses = ["keyword_chunks MATCH ?", f"collection IN ({marks})"]
        args = [match_query, *collection_filters]
        if project:
            clauses.append("project_norm(project_name) = ?")
            args.append(project.strip().casefold())

        scopes, scope_args = [], []
        status = "COALESCE(CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json, '$.status') END, 'active')"
        for collection, filters in collection_filters.items():
            predicates = ["collection = ?"]
            scope_args.append(collection)
            if filters.get("status"):
                predicates.append(f"{status} = ?")
                scope_args.append(filters["status"])
            else:
                predicates.append(f"{status} NOT IN ('superseded','deprecated','cancelled')")
            for field in ("language", "category"):
                if filters.get(field):
                    predicates.append(f"{field} = ?")
                    scope_args.append(filters[field])
            for field, column, operator in (
                ("source_agent", "source_agent", "="),
                ("after", "timestamp", ">="),
                ("before", "timestamp", "<="),
            ):
                if filters.get(field):
                    value = f"CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json, '$.{column}') END"
                    predicates.append(f"({value}) {operator} ?")
                    scope_args.append(filters[field])
            if filters.get("confirmed") is True:
                predicates.append("confirmed = '1'")
            if filters.get("tags"):
                predicates.append("frontmatter_tags LIKE ?")
                scope_args.append(f"%{filters['tags'][0]}%")
            scopes.append("(" + " AND ".join(predicates) + ")")
        clauses.append("(" + " OR ".join(scopes) + ")")
        args.extend(scope_args)
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT chunk_id, collection, content, metadata_json, bm25(keyword_chunks) AS bm25_score
                FROM keyword_chunks
                WHERE {' AND '.join(clauses)}
                ORDER BY bm25_score ASC, collection ASC, chunk_id ASC
                LIMIT ?
                """,
                args,
            ).fetchall()
        results = []
        for row in rows:
            try:
                metadata = json.loads(row["metadata_json"] or "{}")
            except json.JSONDecodeError:
                metadata = {}
            results.append({
                "chunk_id": row["chunk_id"], "collection": row["collection"],
                "content": row["content"] or "", "metadata": metadata or {},
                "bm25": float(row["bm25_score"]),
            })
        return results

    def clear_collection(self, collection: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM keyword_chunks WHERE collection = ?", (collection,)
            )

    def count(self, collection: str | None = None) -> int:
        with self._lock:
            if collection:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM keyword_chunks WHERE collection = ?",
                    (collection,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) AS cnt FROM keyword_chunks"
                ).fetchone()
        return int(row["cnt"] if row else 0)

    def stats(self, collection: str, project_name: str | None = None) -> dict[str, int]:
        where_clauses = ["collection = ?"]
        params: list[Any] = [collection]
        if project_name:
            where_clauses.append("lower(project_name) = lower(?)")
            params.append(project_name)

        with self._lock:
            row = self._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS chunk_count,
                    COUNT(DISTINCT file_path) AS file_count
                FROM keyword_chunks
                WHERE {' AND '.join(where_clauses)}
                """,
                params,
            ).fetchone()
        if not row:
            return {"chunk_count": 0, "file_count": 0}
        return {
            "chunk_count": int(row["chunk_count"] or 0),
            "file_count": int(row["file_count"] or 0),
        }

    def project_file_hashes(self, collection: str, project: str) -> dict[str, set[str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT file_path, json_extract(metadata_json, '$.content_hash') AS hash "
                "FROM keyword_chunks "
                "WHERE collection = ? AND project_name = ?", (collection, project)
            ).fetchall()
        hashes: dict[str, set[str]] = {}
        for row in rows:
            hashes.setdefault(row["file_path"], set()).add(str(row["hash"] or ""))
        return hashes

    def get_file_hash(self, collection: str, file_path: str) -> str:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT metadata_json
                FROM keyword_chunks
                WHERE collection = ? AND file_path = ?
                LIMIT 1
                """,
                (collection, file_path),
            ).fetchone()
        if not row:
            return ""

        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            return ""

        content_hash = metadata.get("content_hash") or metadata.get("source_file_hash")
        return str(content_hash or "")

    def delete_by_file_path(self, collection: str, file_path: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM keyword_chunks WHERE collection = ? AND file_path = ?",
                (collection, file_path),
            )

    def delete_by_project(self, collection: str, project_name: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM keyword_chunks WHERE collection = ? AND lower(project_name) = lower(?)",
                (collection, project_name),
            )

    def get_content(self, collection: str, chunk_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT content FROM keyword_chunks WHERE collection = ? AND chunk_id = ? LIMIT 1",
                (collection, chunk_id),
            ).fetchone()
        return row["content"] if row else None

    def migrate_project_aliases(self, aliases: dict[str, str], *, dry_run: bool) -> int:
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT rowid, project_name, metadata_json FROM keyword_chunks"
            ).fetchall()
            updates = []
            for rowid, name, raw in rows:
                canonical = aliases.get(str(name or "").strip().casefold(), name)
                try:
                    metadata = json.loads(raw or "{}")
                except json.JSONDecodeError:
                    metadata = {}
                changed = alias_metadata_updates(metadata, aliases)
                if changed:
                    raw = json.dumps(metadata | changed, ensure_ascii=True, sort_keys=True)
                if canonical != name or changed:
                    updates.append((canonical, raw, rowid))
            if not dry_run:
                self._conn.executemany(
                    "UPDATE keyword_chunks SET project_name=?, metadata_json=? WHERE rowid=?", updates
                )
        return len(updates)

    def project_names(self, collections: list[str]) -> list[str]:
        if not collections:
            return []
        marks = ",".join("?" for _ in collections)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT DISTINCT project_name FROM keyword_chunks "
                f"WHERE collection IN ({marks}) AND trim(project_name) <> '' ORDER BY project_name",
                collections,
            ).fetchall()
        return [row["project_name"] for row in rows]

    def collection_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT collection, COUNT(*) FROM keyword_chunks GROUP BY collection"
            ).fetchall()
        return dict(rows)

    def collection_ids(self, collection: str) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT chunk_id FROM keyword_chunks WHERE collection = ?",
                (collection,),
            ).fetchall()
        return {row["chunk_id"] for row in rows}

    def delete_by_ids(self, collection: str, ids: list[str]) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "DELETE FROM keyword_chunks WHERE collection = ? AND chunk_id = ?",
                ((collection, chunk_id) for chunk_id in ids),
            )

    @staticmethod
    def _build_match_query(query: str) -> str:
        # Keep symbols commonly used in function names, paths, and error codes.
        tokens = re.findall(r"[A-Za-z0-9_#./:-]+", query)
        cleaned = [t.replace('"', "").strip() for t in tokens if t.strip()]
        if not cleaned:
            return ""
        return " OR ".join(f'"{token}"' for token in cleaned)
