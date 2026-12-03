"""Offline inspection and repair of Chroma metadata rows with missing vectors."""
from hashlib import sha256

from knowledgeforge.core.embedder import Embedder

BATCH_SIZE = 256


def enabled_vector_collections(config) -> list[str]:
    collections = [
        config.code_collection, config.conversations_collection, config.discoveries_collection,
        config.facts_collection, config.runbooks_collection, config.project_overviews_collection,
        config.memory_cards_collection,
    ]
    if config.documents_enabled:
        collections.append(config.docs_collection)
    return [name for name in dict.fromkeys(collections) if name not in config.keyword_only_collections]


def _missing_ids(collection, ids: list[str]) -> list[str]:
    try:
        records = collection.get(ids=ids, include=["embeddings"])
    except Exception as exc:
        # Chroma 1.4.1 fails a whole embedding get when one ID has no vector.
        # Do not reinterpret unrelated I/O or database errors as missing data.
        if "Error finding id" not in str(exc):
            raise
        if len(ids) == 1:
            return ids
        mid = len(ids) // 2
        return _missing_ids(collection, ids[:mid]) + _missing_ids(collection, ids[mid:])

    embeddings = records["embeddings"]
    available = set()
    if embeddings is not None:
        for record_id, vector in zip(records["ids"], embeddings, strict=True):
            if vector is not None and len(vector):
                available.add(record_id)
    return [record_id for record_id in ids if record_id not in available]


def inspect_vectors(store, names: list[str], *, apply: bool = False, embedder: Embedder | None = None,
                    embedding_batch_size: int = 16) -> dict:
    report = {}
    pending = []
    for name in names:
        ids = sorted(store.collection_ids(name))
        report[name] = {"total": len(ids), "missing": [], "repaired": 0}
        if not ids:
            continue
        collection = store._get_collection(name)
        missing = []
        for start in range(0, len(ids), BATCH_SIZE):
            missing.extend(_missing_ids(collection, ids[start:start + BATCH_SIZE]))
        for start in range(0, len(missing), BATCH_SIZE):
            batch = missing[start:start + BATCH_SIZE]
            rows = collection.get(ids=batch, include=["documents", "metadatas"])
            if set(rows["ids"]) != set(batch):
                raise RuntimeError(f"Metadata changed during vector inspection of {name}")
            for record_id, text, meta in zip(rows["ids"], rows["documents"], rows["metadatas"], strict=True):
                project = next(((meta or {}).get(key) for key in
                                ("project_norm", "project_name", "project", "frontmatter_project")
                                if (meta or {}).get(key)), None)
                report[name]["missing"].append({
                    "id": record_id, "project": project,
                    "text_sha256": sha256(text.encode()).hexdigest() if text is not None else None,
                })
                if apply and (not text or not text.strip()):
                    raise RuntimeError(f"Cannot repair {name}/{record_id} without a stored document")
            pending.append((name, collection, rows))

    if not apply or not pending:
        return report
    if embedder is None:
        raise ValueError("Vector repair requires the configured embedder")

    # Obtain all embeddings before changing the store. A provider failure then
    # leaves the index intact and a retry selects only vectors still missing.
    embedded = [
        embedder.embed_batch(rows["documents"], batch_size=embedding_batch_size)
        for _, _, rows in pending
    ]
    for (name, _, rows), vectors in zip(pending, embedded, strict=True):
        if len(vectors) != len(rows["ids"]) or not all(vectors):
            raise RuntimeError(f"Incomplete embeddings for {name}")

    for (name, collection, rows), vectors in zip(pending, embedded, strict=True):
        kwargs = {"ids": rows["ids"], "documents": rows["documents"], "embeddings": vectors}
        if any(rows["metadatas"]):
            kwargs["metadatas"] = rows["metadatas"]
        collection.upsert(**kwargs)
        if _missing_ids(collection, rows["ids"]):
            raise RuntimeError(f"Vector repair verification failed for {name}")
        report[name]["repaired"] += len(rows["ids"])
    return report
