"""Capture and verify the snapshot, and replace the disposable eval corpus."""
import argparse
from collections import defaultdict
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

LIVE = Path.home() / ".local/share/knowledgeforge"
SNAPSHOT = LIVE / "backups/20261203-pre-search-quality"
CORPUS = LIVE / "search-quality-eval-corpus"
DATABASES = ("keyword_index.sqlite3", "memory_registry.sqlite3")
CUTOFF = "2026-12-03"
PRUNED = "eval-pruned.json"


def eligible(metadata):
    date = str((metadata or {}).get("created_at") or "")[:10]
    return not date or date < CUTOFF


def prune():
    from knowledgeforge.core.keyword_index import KeywordIndex
    from knowledgeforge.core.store import VectorStore

    keyword_path = CORPUS / DATABASES[0]
    excluded = defaultdict(set)
    with closing(sqlite3.connect(keyword_path)) as db:
        for collection, chunk_id, metadata in db.execute(
            "SELECT collection, chunk_id, metadata_json FROM keyword_chunks"
        ):
            if not eligible(json.loads(metadata or "{}")):
                excluded[collection].add(chunk_id)

    # Chroma's metadata predicates do not support date-string ranges.
    # Select IDs from its metadata tables, then use its deletion API.
    vectors = defaultdict(list)
    with closing(sqlite3.connect(CORPUS / "chromadb/chroma.sqlite3")) as db:
        for collection, chunk_id in db.execute("""
            SELECT DISTINCT c.name, e.embedding_id
            FROM embedding_metadata AS m
            JOIN embeddings AS e ON e.id = m.id
            JOIN segments AS s ON s.id = e.segment_id
            JOIN collections AS c ON c.id = s.collection
            WHERE s.scope = 'METADATA' AND m.key = 'created_at'
              AND substr(m.string_value, 1, 10) >= ?
        """, (CUTOFF,)):
            vectors[collection].append(chunk_id)
    store = VectorStore(str(CORPUS / "chromadb"))
    keyword = KeywordIndex(str(keyword_path))
    for collection, ids in sorted(vectors.items()):
        store.delete(collection, ids=ids)
        excluded[collection].update(ids)
    for collection, ids in sorted(excluded.items()):
        keyword.delete_by_ids(collection, sorted(ids))
    (CORPUS / PRUNED).write_text(json.dumps({
        collection: sorted(ids) for collection, ids in sorted(excluded.items())
    }, indent=2))
    print(f"Cutoff {CUTOFF}, removed per collection: "
          f"{ {collection: len(ids) for collection, ids in sorted(excluded.items())} }")


def manifest(root):
    paths = [root / name for name in DATABASES]
    paths.extend(sorted(p for p in (root / "chromadb").rglob("*") if p.is_file()))
    entries = []
    for path in paths:
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stat = path.stat()
        entries.append({
            "path": str(path.relative_to(root)), "size": stat.st_size,
            "sha256": digest, "mtime_ns": stat.st_mtime_ns,
        })
    return entries


def verify():
    expected = json.loads((SNAPSHOT / "manifest.json").read_text())
    top_level = {path.name for path in SNAPSHOT.iterdir()}
    if top_level != {*DATABASES, "chromadb", "manifest.json"} or manifest(SNAPSHOT) != expected:
        raise ValueError("Snapshot differs from manifest")
    print(f"Snapshot verified: {len(expected)} files")


def capture():
    # Caller must quiesce all clients before this operation.
    SNAPSHOT.mkdir(mode=0o700, parents=True)
    for name in DATABASES:
        with closing(sqlite3.connect((LIVE / name).as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(SNAPSHOT / name)) as target:
                source.backup(target)
    shutil.copytree(LIVE / "chromadb", SNAPSHOT / "chromadb")


def seal():
    for name in DATABASES:
        with closing(sqlite3.connect((SNAPSHOT / name).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            checks = db.execute("pragma integrity_check").fetchall()
        if checks != [("ok",)]:
            raise ValueError(f"{name}: {checks}")
        print(f"{name}: ok")
    with (SNAPSHOT / "manifest.json").open("x") as stream:
        json.dump(manifest(SNAPSHOT), stream, indent=2)


def reset():
    verify()
    if CORPUS.resolve() != CORPUS:
        raise ValueError("Refusing to replace a redirected corpus path")
    if CORPUS.exists():
        shutil.rmtree(CORPUS)
    shutil.copytree(SNAPSHOT, CORPUS, ignore=shutil.ignore_patterns("manifest.json"))
    prune()
    print(f"Restored {CORPUS}; migrations applied: none")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "seal", "verify", "reset"))
    args = parser.parse_args()
    {"capture": capture, "seal": seal, "verify": verify, "reset": reset}[args.action]()
