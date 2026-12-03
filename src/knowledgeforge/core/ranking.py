"""Global lexical and vector reciprocal rank fusion."""
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class RankingParameters:
    query: str
    k: int
    vector_weight: float
    keyword_weight: float
    min_cosine: float
    min_matched_terms: int


def terms(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.casefold()))


def fuse(vector_hits: list[dict], keyword_hits: list[dict], params: RankingParameters) -> list[dict]:
    """Fuse the vector and BM25 rankings, with one entry per collection and ID."""
    merged = {}
    ranked_vectors = sorted(vector_hits, key=lambda hit: (
        -hit["cosine"], hit["collection"], hit["chunk_id"],
    ))
    for hits, weight, leg in ((ranked_vectors, params.vector_weight, "vector"),
                              (keyword_hits, params.keyword_weight, "keyword")):
        for rank, hit in enumerate(hits):
            key = (hit["collection"], hit["chunk_id"])
            entry = merged.setdefault(key, {**hit, "rrf": 0.0})
            entry["rrf"] += weight / (params.k + rank + 1)
            if leg == "keyword":
                entry["kw_rank"] = rank
                entry["bm25"] = hit["bm25"]

    max_weight = (params.vector_weight if vector_hits else 0.0) + (
        params.keyword_weight if keyword_hits else 0.0
    )
    if not max_weight:
        return []
    query_terms = terms(params.query)
    required_terms = min(params.min_matched_terms, max(1, len(query_terms)))
    survivors = []
    for hit in merged.values():
        matched = sorted(query_terms & terms(hit["content"]))
        cosine = hit.get("cosine")
        if (cosine is None or cosine < params.min_cosine) and len(matched) < required_terms:
            continue
        hit["matched_terms"] = matched
        hit["score"] = hit["rrf"] * (params.k + 1) / max_weight * (0.85 + 0.15 * hit["trust"])
        survivors.append(hit)
    return sorted(survivors, key=lambda hit: (-hit["score"], hit["collection"], hit["chunk_id"]))
