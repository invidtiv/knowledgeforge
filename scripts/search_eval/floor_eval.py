"""Measure ranked results and the lexical relevance floor on the frozen corpus."""
import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import mean

from corpus import CORPUS, LIVE, verify
from run_eval import FIXTURES, assert_default_notes, config_for, data_path


def probe(engine, indexed, cache, replay=None, *, default_collections=False):
    """Call the engine and retain full returned notes and pre-cutoff candidate IDs."""
    config = engine.config
    collections = engine._filter_enabled_collections([
        config.facts_collection, config.runbooks_collection, config.project_overviews_collection,
        config.memory_cards_collection, config.docs_collection, config.code_collection,
        config.discoveries_collection,
    ])
    original = engine.store.query, engine.keyword_index.search_global, engine._collapse_search_hits
    ranked = []
    query = project = None

    def leg(key, operation, *args, **kwargs):
        if replay is None:
            return operation(*args, **kwargs)
        if key not in replay:
            replay[key] = operation(*args, **kwargs)
        return replay[key]

    def vector(*args, **kwargs):
        return leg((query, project, kwargs["collection"]), original[0], *args, **kwargs)

    def keyword(*args, **kwargs):
        return leg((query, project, tuple(args[1])), original[1], *args, **kwargs)

    def collect(hits, threshold):
        ranked.extend((hit["collection"], hit["chunk_id"]) for hit in hits)
        return original[2](hits, threshold)

    embed = engine.embedder.embed_query
    engine.embedder.embed_query = cache.__getitem__
    engine.store.query = vector
    engine.keyword_index.search_global = keyword
    engine._collapse_search_hits = collect
    rows = []
    try:
        for index, item in indexed:
            query, project = item["query"], item["project"]
            ranked.clear()
            result = engine.search(
                query=query, project=project, collections=None if default_collections else collections,
                include_conversations=False,
            )
            rows.append(dict(index=index, **item, confidence=result.confidence,
                             ranked=list(ranked), results=[
                                 {"key": [note.collection, note.chunk_id], "cosine": note.similarity,
                                  "matched_terms": note.matched_terms, "text": note.content}
                                 for note in result.results
                             ]))
            if default_collections:
                assert_default_notes(engine, result, collections, query=query, project=project)
    finally:
        engine.store.query, engine.keyword_index.search_global, engine._collapse_search_hits = original
        engine.embedder.embed_query = embed
    return rows


def summary(rows):
    return {"n": len(rows), "mean": mean(len(row["results"]) for row in rows),
            "max": max(len(row["results"]) for row in rows),
            "confidence": dict(Counter(row["confidence"] for row in rows))}


def calibrate(engine, negatives, real, cache):
    labels = {
        label["index"]: {tuple(note["key"]) for note in label["notes"] if note["grade"] == 2}
        for label in json.loads((FIXTURES / "search_eval_gold.json").read_text())
        if label["index"] % 2 == 0 and any(note["grade"] == 2 for note in label["notes"])
    }
    negative_even = [(index, item) for index, item in enumerate(negatives) if index % 2 == 0]
    gold_even = [(index, item) for index, item in enumerate(real) if index in labels]
    cached_legs, trials = {}, []
    settings = ((fraction, share) for fraction in (0.01, 0.02, 0.04)
                for share in (0.25, 0.35, 0.45, 0.55, 0.65, 0.75, 0.85))
    for fraction, share in settings:
        engine.config.search_rescue_max_df_fraction = fraction
        engine.config.search_rescue_min_idf_share = share
        no_answer = summary(probe(engine, negative_even, cache, cached_legs))
        ranked = probe(engine, gold_even, cache, cached_legs)
        retained = sum(len(labels[row["index"]] & set(row["ranked"])) for row in ranked)
        recall = mean(sum(tuple(hit["key"]) in labels[row["index"]] for hit in row["results"])
                      / len(labels[row["index"]]) for row in ranked)
        trials.append({"fraction": fraction, "share": share, "negatives": no_answer,
                       "retained": retained, "labelled": sum(map(len, labels.values())),
                       "gold_recall_at_6": recall})
    passing = [trial for trial in trials if trial["retained"] == trial["labelled"]
               and trial["negatives"]["mean"] <= 1 and trial["negatives"]["max"] <= 3
               and set(trial["negatives"]["confidence"]) == {"low"}]
    selected = min(passing, key=lambda trial: (
        -trial["gold_recall_at_6"], trial["negatives"]["mean"], trial["share"], trial["fraction"],
    ), default=None)
    return {"selected": selected, "trials": trials}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--calibrate", action="store_true")
    parser.add_argument("--default-collections", action="store_true")
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(LIVE.resolve()):
        parser.error("Place output outside the live data tree")
    from knowledgeforge.core.engine import KnowledgeForgeEngine

    config = config_for(data_path(CORPUS))
    config.query_log_enabled = False
    engine = KnowledgeForgeEngine(config, reconcile_on_startup=False)
    cache = json.loads(args.cache.read_text())[f"{config.embedding_provider}:{config.embedding_model}"]
    negatives = json.loads((FIXTURES / "search_eval_negatives.json").read_text())
    real = json.loads((FIXTURES / "search_eval_queries.json").read_text())
    if args.calibrate:
        report = calibrate(engine, negatives, real, cache)
        print(json.dumps(report["selected"]))
    else:
        probes = probe(engine, enumerate(negatives), cache, default_collections=args.default_collections)
        measures = {
            "all": summary(probes),
            "even": summary([row for row in probes if row["index"] % 2 == 0]),
            "odd": summary([row for row in probes if row["index"] % 2 == 1]),
        }
        report = {"negatives": probes, "summary": measures,
                  "real": probe(engine, enumerate(real), cache, default_collections=args.default_collections)}
        print(json.dumps(measures))
    args.output.write_text(json.dumps(report, indent=2))
    verify()


if __name__ == "__main__":
    main()
