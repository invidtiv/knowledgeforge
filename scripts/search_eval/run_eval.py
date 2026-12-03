"""Measure the engine's hybrid search against the disposable corpus."""
import argparse
from collections import defaultdict
import json
from math import log2
from pathlib import Path
import re
from statistics import median, mean
from time import perf_counter

from corpus import CORPUS, CUTOFF, DATABASES, LIVE, PRUNED, eligible, verify

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests/fixtures"
TOPICS = [
    ("tailagent", ("tailagent", "agent-bridge")),
    ("c10 task", ("tailagent", "agent-bridge")),
    ("remote-play", ("remote-play",)), ("rp-agent", ("remote-play",)),
    ("androidsyncapp", ("androidsynch",)), ("fill-map-hub", ("fill-map",)),
    ("ldlinux", ("fill-map",)), ("bsrebuild", ("bsrebuild", "bsbuilds", "bs rebuild")),
    ("battlesim", ("battlesim",)), ("bskillcount", ("bskillcount",)),
    ("claude config", ("claude",)), ("knowledgeforge", ("knowledgeforge",)),
    ("sentryog", ("sentryog",)),
]


def data_path(path):
    resolved = path.expanduser().resolve()
    if resolved == LIVE.resolve() or resolved != CORPUS:
        raise ValueError(f"Refusing data directory {resolved}; expected {CORPUS}")
    for name in (*DATABASES, "chromadb/chroma.sqlite3", PRUNED):
        if not (resolved / name).is_file():
            raise ValueError(f"Missing corpus file {name}; run corpus.py reset")
    for item in resolved.rglob("*"):
        if item.is_symlink() or (item.is_file() and item.stat().st_nlink != 1):
            raise ValueError(f"Corpus contains a linked file: {item}")
    return resolved


def config_for(path):
    from knowledgeforge.config import KnowledgeForgeConfig

    paths = dict(zip(("chroma_persist_dir", "keyword_index_path", "memory_registry_path"),
                     (path / "chromadb", *(path / name for name in DATABASES))))
    import yaml
    settings = yaml.safe_load((ROOT / "config.yaml").read_text())
    settings.update(data_dir=str(path), **{key: str(value) for key, value in paths.items()})
    return KnowledgeForgeConfig(**settings)


def norm(value):
    return str(value or "").strip().lower()


def project(metadata):
    return norm(metadata.get("project") or metadata.get("project_name") or
                metadata.get("frontmatter_project"))


def keywords(query):
    return sorted({
        token.lower() for token in re.findall(r"[A-Za-z0-9_.]+", query)
        if ("_" in token and len(token) > 6)
        or re.fullmatch(r"\d+\.\d+\.\d+", token)
        or re.fullmatch(r"[A-Z][A-Z0-9_]{7,}", token)
    })


def catalog(engine, collections):
    cards = {}
    identity = {}
    for col in engine.store.client.list_collections():
        if col.name not in collections:
            continue
        for offset in range(0, col.count(), 1000):
            rows = col.get(limit=1000, offset=offset, include=["documents", "metadatas"])
            for cid, doc, meta in zip(rows["ids"], rows["documents"], rows["metadatas"]):
                key = (col.name, cid)
                meta = meta or {}
                identity[(col.name, doc or "")] = key
                if col.name == engine.config.memory_cards_collection:
                    active = meta.get("status") not in {"superseded", "deprecated", "cancelled"}
                else:
                    active = meta.get("status", "active") == "active"
                if active and col.name != engine.config.code_collection:
                    cards[key] = (project(meta), norm(doc))
    return cards, identity


def result_key(result, retrieved, identity):
    col = result.collection
    content = result.content
    serialized = json.dumps(result.metadata or {}, sort_keys=True)
    return retrieved.get((col, content, serialized)) or identity[(col, content)]


def percentile90(values):
    return sorted(values)[min(len(values) - 1, int(len(values) * 0.9))]


def evaluate(engine, queries, cache, pools, excluded):
    cfg = engine.config
    collections = engine._filter_enabled_collections([
        cfg.facts_collection, cfg.runbooks_collection, cfg.project_overviews_collection,
        cfg.memory_cards_collection, cfg.docs_collection, cfg.code_collection,
        cfg.discoveries_collection,
    ])
    cards, identity = catalog(engine, collections)
    raw_vector, raw_keyword = engine.store.query, engine.keyword_index.search
    embed = engine.embedder.embed_query
    vector, keyword = [], []
    embedding_seconds = 0

    def cached(query):
        nonlocal embedding_seconds
        start = perf_counter()
        if query not in cache:
            cache[query] = embed(query)
        embedding_seconds += perf_counter() - start
        return cache[query]

    def track_vector(*args, **kwargs):
        raw = raw_vector(*args, **kwargs)
        col = kwargs["collection"]
        if raw.get("ids"):
            vector.extend(
                (distance, (col, cid), doc or "", meta or {})
                for distance, cid, doc, meta in zip(raw["distances"][0], raw["ids"][0],
                                                     raw["documents"][0], raw["metadatas"][0])
            )
        return raw

    def track_keyword(*args, **kwargs):
        raw = raw_keyword(*args, **kwargs)
        keyword.extend(
            (item["bm25_score"], (item["collection"], item["chunk_id"]),
             item["content"] or "", item["metadata"] or {})
            for item in raw
        )
        return raw

    engine.embedder.embed_query = cached
    engine.store.query = track_vector
    engine.keyword_index.search = track_keyword
    rows = []
    for index, item in enumerate(queries):
        query, filter_project = item["query"], item["project"]
        start_embedding = embedding_seconds
        start = perf_counter()
        response = engine.search(query=query, project=filter_project, collections=collections,
                                 max_results=20 if pools else 6)
        embed_elapsed = embedding_seconds - start_embedding
        elapsed = perf_counter() - start - embed_elapsed
        retrieved = {
            (key[0], content, json.dumps(meta, sort_keys=True)): key
            for _, key, content, meta in vector + keyword
        }
        results = [
            (result_key(result, retrieved, identity), result)
            for result in response.results
        ]
        if any(key in excluded or not eligible(result.metadata) for key, result in results):
            raise AssertionError(f"Query {index} returned a post-cutoff result")
        targets = next((targets for trigger, targets in TOPICS if trigger in query.lower()), None)
        top6 = {key for key, _ in results[:6]}
        tokens = {}
        for token in keywords(query):
            holders = {key for key, (proj, doc) in cards.items()
                       if token in doc and (not filter_project or proj == norm(filter_project))}
            if 1 <= len(holders) <= 8:
                tokens[token] = bool(holders & top6)
        topic = None
        singleton = None
        if not filter_project:
            if targets:
                topic = sum(
                    any(target in project(result.metadata) or target in norm(result.metadata.get("file_path"))
                        for target in targets) for _, result in results[:5]
                ) / 5
            singleton = any(key[0] in (cfg.facts_collection, cfg.runbooks_collection)
                            for key, _ in results[:3])
        row = dict(index=index, **item, topic=topic, identifiers=tokens, singleton=singleton,
                   keys=[key for key, _ in results], results=len(response.results),
                   search_seconds=elapsed, embedding_seconds=embed_elapsed)
        if pools:
            baselines = [(0, key, result.content, result.metadata) for key, result in results]
            row["pools"] = {}
            for name, candidates in (("baseline", baselines), ("keyword-only", sorted(keyword, key=lambda x: (x[0], x[1]))),
                                     ("vector-only", sorted(vector, key=lambda x: (x[0], x[1])))):
                row["pools"][name] = [
                    {"key": key, "content": content, "metadata": meta}
                    for _, key, content, meta in candidates
                    if eligible(meta) and meta.get("status") not in {"superseded", "deprecated", "cancelled"}
                    and (not filter_project or engine._metadata_matches_project(meta, filter_project))
                ][:20]
        rows.append(row)
        vector.clear()
        keyword.clear()
    return rows


def summarize(rows, gold):
    topics = [row["topic"] for row in rows if row["topic"] is not None]
    ids = [match for row in rows for match in row["identifiers"].values()]
    singletons = [row["singleton"] for row in rows if row["singleton"] is not None]
    elapsed = [row["search_seconds"] for row in rows]
    embedding = [row["embedding_seconds"] for row in rows]
    metrics = dict(
        on_topic_at_5=[mean(topics), len(topics)],
        identifier_recall_at_6=[sum(ids), len(ids)],
        singleton_in_top_3=[sum(singletons), len(singletons)],
        trimmed=sum(row["results"] < 6 for row in rows),
        result_counts=[row["results"] for row in rows],
        search_seconds_p50_p90=[median(elapsed), percentile90(elapsed)],
        embedding_seconds_p50_p90=[median(embedding), percentile90(embedding)],
    )
    if gold:
        hits = defaultdict(list)
        for label in gold:
            grades = {tuple(note["key"]): note["grade"] for note in label["notes"]}
            expected = {key for key, grade in grades.items() if grade == 2}
            keys = [tuple(key) for key in rows[label["index"]]["keys"]]
            rows[label["index"]]["unjudged_at_3"] = [key for key in keys[:3] if key not in grades]
            dcg = sum((2 ** grades.get(key, 0) - 1) / log2(rank + 1)
                      for rank, key in enumerate(keys[:6], 1))
            ideal = sum((2 ** grade - 1) / log2(rank + 1)
                        for rank, grade in enumerate(sorted(grades.values(), reverse=True)[:6], 1))
            hits["gold_ndcg_at_6"].append(dcg / ideal)
            ranks = [rank for rank, key in enumerate(rows[label["index"]]["keys"], 1)
                     if tuple(key) in expected]
            hits["gold_mrr_at_6"].append(1 / min(ranks) if ranks else 0)
            for k in (3, 6):
                hits[f"gold_recall_at_{k}"].append(sum(rank <= k for rank in ranks) / len(expected))
        metrics.update({key: mean(values) for key, values in hits.items()})
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=CORPUS)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pools", action="store_true")
    args = parser.parse_args()
    try:
        path = data_path(args.data_dir)
        for output in (args.cache, args.output):
            if output.resolve().is_relative_to(LIVE.resolve()):
                raise ValueError("Place cache and reports outside the live data tree")
    except ValueError as exc:
        parser.error(str(exc))
    import sqlite3
    from knowledgeforge.core.engine import KnowledgeForgeEngine

    def counts():
        with sqlite3.connect(path / DATABASES[0]) as db:
            return dict(db.execute("select collection, count(*) from keyword_chunks group by collection"))

    config = config_for(path)
    print("Keyword rows before:", counts(), flush=True)
    engine = KnowledgeForgeEngine(config)
    print("Keyword rows after:", counts(), flush=True)
    queries = json.loads((FIXTURES / "search_eval_queries.json").read_text())
    gold_path = FIXTURES / "search_eval_gold.json"
    gold = json.loads(gold_path.read_text()) if gold_path.exists() and not args.pools else []
    if gold and (len(gold) != 25 or len({label["index"] for label in gold}) != 25
                 or any(not label["notes"] for label in gold)):
        raise ValueError("Expected 25 distinct labelled gold queries with relevant notes")
    cache = json.loads(args.cache.read_text()) if args.cache.exists() else {}
    model_cache = cache.setdefault(f"{config.embedding_provider}:{config.embedding_model}", {})
    excluded = {(collection, key)
                for collection, keys in json.loads((path / PRUNED).read_text()).items()
                for key in keys}
    rows = evaluate(engine, queries, model_cache, args.pools, excluded)
    metrics = summarize(rows, gold) if not args.pools else {}
    metrics["excluded_corpus_notes"] = len(excluded)
    metrics["cutoff"] = CUTOFF
    args.cache.write_text(json.dumps(cache))
    args.output.write_text(json.dumps({"metrics": metrics, "queries": rows}, indent=2))
    print(json.dumps({key: val for key, val in metrics.items() if key != "result_counts"}, indent=2))
    verify()


if __name__ == "__main__":
    main()
