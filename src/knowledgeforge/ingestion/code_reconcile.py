"""Incrementally reconcile configured code against the filesystem and Git index."""
from hashlib import sha256
from pathlib import Path
from time import monotonic
from uuid import uuid4

from knowledgeforge.ingestion.chunker import compute_file_hash


def replace_code_file(engine, path: str, project: str, *, remove: bool = False, force: bool = False) -> int:
    """Stage a file version before switching either index away from its old version."""
    collection = engine.config.code_collection
    if not remove:
        expected = compute_file_hash(path)
        chunks = engine.code_parser.parse_file(path, project)
        if compute_file_hash(path) != expected or any(c.content_hash != expected for c in chunks):
            raise RuntimeError(f"File changed while being parsed: {path}")
    else:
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
    old = engine.store.get(collection, where={"file_path": path}, include_embeddings=True)
    old_ids = set(old["ids"])
    new_ids = [record_id for record_id in ids if record_id not in old_ids]
    stale_ids = [record_id for record_id in old["ids"] if record_id not in ids]

    keyword_replaced = False
    try:
        if ids:
            engine.store.add(collection, ids, texts, embeddings, metadata)
        engine.keyword_index.upsert_chunks(collection, ids, texts, metadata, remove_ids=stale_ids)
        keyword_replaced = True
        if stale_ids:
            engine.store.delete(collection, ids=stale_ids)
    except Exception:
        if keyword_replaced:
            if old["ids"]:
                engine.store.add(collection, old["ids"], old["documents"],
                                 old["embeddings"].tolist(), old["metadatas"])
            engine.keyword_index.upsert_chunks(collection, old["ids"], old["documents"],
                                               old["metadatas"], remove_ids=new_ids)
        if new_ids:
            engine.store.delete(collection, ids=new_ids)
        raise
    return len(ids)


def reconcile_project(
    engine, project: dict, *, max_files: int, deadline: float, empty: dict, force: bool = False
) -> dict:
    name, root = project["name"], project["path"]
    if not Path(root).is_dir():
        raise FileNotFoundError(f"Configured project root is missing: {root}")

    files = engine._scan_project_files(root, name)["code"]
    indexed = engine.keyword_index.project_file_hashes(engine.config.code_collection, name)
    present = set(files)
    handled = written = removed = 0

    for path in sorted(indexed.keys() - present):
        if handled >= max_files or monotonic() >= deadline:
            return dict(done=False, handled=handled, written=written, removed=removed)
        replace_code_file(engine, path, name, remove=True)
        handled += 1
        removed += 1

    for path in sorted(files, key=indexed.__contains__):
        if monotonic() >= deadline:
            return dict(done=False, handled=handled, written=written, removed=removed)
        content_hash = compute_file_hash(path)
        if not force and (indexed.get(path) == {content_hash} or empty.get(path) == content_hash):
            continue
        if handled >= max_files:
            return dict(done=False, handled=handled, written=written, removed=removed)
        count = replace_code_file(engine, path, name, force=force)
        if count == 0:
            empty[path] = content_hash
        written += count
        handled += 1

    return dict(done=True, handled=handled, written=written, removed=removed)
