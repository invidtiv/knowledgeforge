"""Incrementally reconcile configured code against the filesystem and Git index."""
from hashlib import sha256
from pathlib import Path
from time import monotonic
from uuid import uuid4

from knowledgeforge.ingestion.chunker import compute_file_hash


def replace_code_file(engine, path: str, project: str, *, remove: bool = False, force: bool = False) -> int:
    """Stage a file version before switching either index away from its old version."""
    collection = engine.config.code_collection
    old = engine.store.get(collection, where={"file_path": path}, include_embeddings=True)
    if not remove:
        expected = compute_file_hash(path)
        if (old["ids"] and not force
                and all(meta.get("content_hash") == expected for meta in old["metadatas"])
                and engine.keyword_index.get_file_hash(collection, path) == expected):
            return 0
        chunks = engine.code_parser.parse_file(path, project)
        if compute_file_hash(path) != expected or any(c.content_hash != expected for c in chunks):
            raise RuntimeError(f"File changed while being parsed: {path}")
    else:
        if not old["ids"]:
            engine.keyword_index.delete_by_file_path(collection, path)
            return 0
        chunks = []
    revision = uuid4().hex if force else ""
    ids = [
        sha256(f"{chunk.chunk_id}:{chunk.content_hash}:{project}:{revision}".encode()).hexdigest()
        for chunk in chunks
    ]
    texts = [c.content for c in chunks]
    metadata = [c.to_metadata() for c in chunks]
    embeddings = engine._embed_code_chunks(texts) if texts else []
    if not remove and compute_file_hash(path) != expected:
        raise RuntimeError(f"File changed while being embedded: {path}")
    old_ids = set(old["ids"])
    new_ids = [record_id for record_id in ids if record_id not in old_ids]
    stale_ids = [record_id for record_id in old["ids"] if record_id not in ids]

    keyword_replaced = False
    try:
        if ids:
            engine.store.add(collection, ids, texts, embeddings, metadata)
        engine.keyword_index.upsert_chunks(collection, ids, texts, metadata, remove_ids=old["ids"])
        keyword_replaced = True
        if stale_ids:
            engine.store.delete(collection, ids=stale_ids)
    except Exception:
        if keyword_replaced:
            if old["ids"]:
                engine.store.add(collection, old["ids"], old["documents"],
                                 old["embeddings"].tolist(), old["metadatas"])
            engine.keyword_index.upsert_chunks(collection, old["ids"], old["documents"],
                                               old["metadatas"], remove_ids=ids)
        if new_ids:
            engine.store.delete(collection, ids=new_ids)
        raise
    return len(ids)


def reconcile_project(
    engine, project: dict, *, max_files: int, deadline: float, work: dict | None = None,
    force: bool = False,
) -> dict:
    from knowledgeforge.ingestion.path_rules import is_excluded_code_test, is_tracked_project_file, should_ignore_project_path

    name, root_name = project["name"], project["path"]
    root = Path(root_name).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Configured project root is missing: {root}")

    collection = engine.config.code_collection
    if work is None:
        work = {}
    if "paths" not in work:
        files = engine._scan_project_files(str(root), name)["code"]
        indexed = engine.keyword_index.project_file_hashes(collection, name)
        stale = sorted(indexed.keys() - set(files))
        changed = [
            path for path in files if force or indexed.get(path) != {compute_file_hash(path)}
        ]
        work["paths"] = [[path, True] for path in stale] + [[path, False] for path in changed]

    override = engine.config.get_project_ingest_override(name)
    ignore = [*engine.config.ignore_patterns, *override.ignore_patterns]
    test_patterns = engine.config.get_code_test_patterns(name)
    handled = written = removed = consumed = 0

    try:
        for path, planned_removal in work["paths"]:
            if handled >= max_files or monotonic() >= deadline:
                break
            candidate = Path(path)
            eligible = (not override.skip_code and candidate.is_relative_to(root)
                        and candidate.is_file() and candidate.resolve() == candidate
                        and not should_ignore_project_path(candidate, root, ignore)
                        and not is_excluded_code_test(candidate, root, test_patterns)
                        and is_tracked_project_file(candidate, root))
            if not eligible and not planned_removal:
                # A path that disappeared after planning still needs removal if it was indexed.
                if engine.keyword_index.get_file_hash(collection, path):
                    planned_removal = True
            if not eligible and not planned_removal:
                consumed += 1
                continue
            count = replace_code_file(engine, path, name, remove=not eligible, force=force)
            written += count
            removed += not eligible
            handled += 1
            consumed += 1
    finally:
        del work["paths"][:consumed]

    return dict(done=not work["paths"], handled=handled, written=written, removed=removed)
