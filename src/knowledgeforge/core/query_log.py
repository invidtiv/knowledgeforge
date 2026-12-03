"""Local SQLite telemetry for KnowledgeForge searches and context reads."""
from collections import Counter
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import threading

from knowledgeforge.auth.sanitizer import sanitize_text, sanitize_value

SEARCH_COLUMNS = (
    "ts", "surface", "tool", "query", "args_json", "project", "collections",
    "n_candidates", "n_returned", "latency_ms", "embed_ms", "errors_json", "results_json",
)
JSON_COLUMNS = ("args_json", "collections", "errors_json", "results_json")
FOLLOWUP_WINDOW = timedelta(minutes=10)


def timestamp(value=None):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


class QueryLog:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / "query_log.sqlite3"
        self._write_lock = threading.Lock()

    @contextmanager
    def _connect(self, write=False):
        with (self._write_lock if write else nullcontext()):
            if write:
                if not self.path.exists():
                    descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
                    os.close(descriptor)
                if not self.path.stat().st_mode & 0o200:
                    raise PermissionError("query log is read-only")
                db = sqlite3.connect(self.path, timeout=1)
            else:
                db = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            db.row_factory = sqlite3.Row
            try:
                if write:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.executescript("""
                        CREATE TABLE IF NOT EXISTS search_events (
                            id INTEGER PRIMARY KEY, ts TEXT NOT NULL, surface TEXT NOT NULL,
                            tool TEXT NOT NULL, query TEXT NOT NULL, args_json TEXT NOT NULL,
                            project TEXT, collections TEXT NOT NULL, n_candidates INTEGER NOT NULL,
                            n_returned INTEGER NOT NULL, latency_ms REAL NOT NULL, embed_ms REAL NOT NULL,
                            errors_json TEXT NOT NULL, results_json TEXT NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS search_events_ts ON search_events(ts);
                        CREATE TABLE IF NOT EXISTS context_fetches (
                            ts TEXT NOT NULL, surface TEXT NOT NULL, ref TEXT NOT NULL,
                            start_line INTEGER NOT NULL, line_count INTEGER NOT NULL
                        );
                        CREATE INDEX IF NOT EXISTS context_fetches_ts ON context_fetches(ts);
                    """)
                elif not db.execute("SELECT 1 FROM sqlite_master WHERE name='search_events'").fetchone():
                    yield None
                    return
                with db:
                    yield db
            finally:
                db.close()

    def append(self, event):
        columns = ", ".join(SEARCH_COLUMNS)
        event = event | {
            "query": sanitize_text(event["query"]),
            "project": sanitize_value(event["project"]),
            "args_json": sanitize_value(event["args_json"]),
            "results_json": [
                result | {key: sanitize_value(result.get(key))
                          for key in ("title", "project", "ref", "file_path")}
                for result in event["results_json"]
            ],
        }
        values = [json.dumps(event[key]) if key in JSON_COLUMNS else event[key] for key in SEARCH_COLUMNS]
        with self._connect(write=True) as db:
            db.execute(f"INSERT INTO search_events ({columns}) VALUES ({','.join('?' for _ in values)})", values)

    def context(self, surface, ref, start_line, line_count):
        with self._connect(write=True) as db:
            db.execute("INSERT INTO context_fetches VALUES (?, ?, ?, ?, ?)",
                       (timestamp(), surface, sanitize_text(ref), start_line, line_count))

    def prune(self, retention_days, now=None):
        if not self.path.exists():
            return 0
        cutoff = timestamp((now or datetime.now(timezone.utc)) - timedelta(days=retention_days))
        with self._connect(write=True) as db:
            removed = db.execute("DELETE FROM search_events WHERE ts < ?", (cutoff,)).rowcount
            return removed + db.execute("DELETE FROM context_fetches WHERE ts < ?", (cutoff,)).rowcount

    def events(self, since=None, limit=None, latest=False):
        if not self.path.exists():
            return []
        params = [timestamp(since)] if since else []
        where = " WHERE ts >= ?" if since else ""
        order = "DESC" if latest else "ASC"
        limit_sql = " LIMIT ?" if limit is not None else ""
        if limit is not None:
            params.append(limit)
        with self._connect() as db:
            if db is None:
                return []
            rows = db.execute(
                f"SELECT * FROM search_events{where} ORDER BY id {order}{limit_sql}", params
            ).fetchall()
        return [dict(row) | {key: json.loads(row[key]) for key in JSON_COLUMNS} for row in rows]

    def error_rate_last_hour(self, now=None) -> dict:
        if now is None:
            now = datetime.now(timezone.utc)
        cutoff = timestamp(now - timedelta(hours=1))
        total = failed = 0
        if self.path.is_file():
            with self._connect() as db:
                if db is not None:
                    total, failed = db.execute(
                        "SELECT COUNT(*), COUNT(CASE WHEN errors_json <> '[]' THEN 1 END) "
                        "FROM search_events WHERE ts >= ?",
                        (cutoff,),
                    ).fetchone()
        return {"searches": total, "failed": failed, "rate": failed / total if total else 0.0}

    def stats(self, days, now=None):
        cutoff = timestamp((now or datetime.now(timezone.utc)) - timedelta(days=days))
        events = self.events(since=cutoff)
        errors = Counter(
            collection for event in events for error in event["errors_json"]
            for collection in (error.get("collections") or [error.get("collection") or "request"])
        )
        latencies = sorted(event["latency_ms"] for event in events)
        embedding = sorted(event["embed_ms"] for event in events)

        def percentile(values, proportion):
            return values[math.ceil(proportion * len(values)) - 1] if values else None

        def rate(count):
            return count / len(events) if events else 0.0

        followed = 0
        if events:
            with self._connect() as db:
                fetches = db.execute(
                    "SELECT ts, surface, ref FROM context_fetches WHERE ts >= ? ORDER BY ts", (cutoff,)
                ).fetchall()
            newest = {}
            pending = iter(sorted(events, key=lambda event: event["ts"]))
            event = next(pending, None)
            matched = set()
            for fetch in fetches:
                while event and event["ts"] <= fetch["ts"]:
                    for result in event["results_json"]:
                        for ref in (result.get("ref"), result.get("file_path")):
                            if ref:
                                newest[event["surface"], ref] = event
                    event = next(pending, None)
                candidate = newest.get((fetch["surface"], fetch["ref"]))
                if candidate and (datetime.fromisoformat(fetch["ts"]) -
                                  datetime.fromisoformat(candidate["ts"])) <= FOLLOWUP_WINDOW:
                    matched.add(candidate["id"])
            followed = len(matched)
        return {
            "searches": len(events),
            "zero_result_rate": rate(sum(event["n_returned"] == 0 for event in events)),
            "errors_by_collection": dict(errors),
            "keyword_only_responses": sum(
                any(error.get("leg") == "embedding" and error.get("fallback") == "keyword_only"
                    for error in event["errors_json"])
                for event in events
            ),
            "vector_fallbacks_by_collection": dict(Counter(
                error["collection"] for event in events for error in event["errors_json"]
                if error.get("leg") == "vector" and error.get("fallback") == "unfiltered"
            )),
            "latency_ms_p50": percentile(latencies, 0.50),
            "latency_ms_p90": percentile(latencies, 0.90),
            "embed_ms_p50": percentile(embedding, 0.50),
            "embed_ms_p90": percentile(embedding, 0.90),
            "context_followup_rate": rate(followed),
        }
