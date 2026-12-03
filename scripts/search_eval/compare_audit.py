"""Write per-query metric differences against the preserved December 3 audit."""
import argparse
from pathlib import Path
import json
import re
import sqlite3

from corpus import SNAPSHOT
from run_eval import TOPICS, norm


def audit_rows(directory):
    # Load only the original definitions, excluding analyze.py's report and writes.
    source = (directory / "analyze.py").read_text().split('print("== codebase', 1)[0]
    source = source.replace("/tmp/kf-audit/replay.json", str(directory / "replay.json"))
    namespace = {}
    exec(compile(source, str(directory / "analyze.py"), "exec"), namespace)
    docs = {}
    with sqlite3.connect((SNAPSHOT / "keyword_index.sqlite3").as_uri()
                         + "?mode=ro&immutable=1", uri=True) as db:
        for cid, col, proj, doc, meta in db.execute(
            "select chunk_id, collection, project_name, content, metadata_json "
            "from keyword_chunks where collection in ('memory_cards','codebase')"
        ):
            if json.loads(meta or "{}").get("status") not in {"superseded", "deprecated", "cancelled"}:
                docs[col, cid] = (norm(proj), norm(doc))
    with sqlite3.connect((SNAPSHOT / "chromadb/chroma.sqlite3").as_uri()
                         + "?mode=ro&immutable=1", uri=True) as db:
        for col, cid, proj, doc, status in db.execute("""
            select c.name, e.embedding_id,
                   max(case when md.key='project' then md.string_value end),
                   max(case when md.key='chroma:document' then md.string_value end),
                   max(case when md.key='status' then md.string_value end)
            from embeddings e join embedding_metadata md on md.id=e.id
            join segments s on s.id=e.segment_id join collections c on c.id=s.collection
            where s.scope='METADATA' and c.name in ('discoveries','facts','runbooks')
            group by c.name, e.embedding_id
        """):
            if not status or status == "active":
                docs[col, cid] = (norm(proj), norm(doc))

    for row in namespace["R"]:
        results, merged = namespace["current"](row)
        top6 = [(r["col"], r["id"]) for r in results[:6]]
        topic, singleton = None, None
        if not row["project"]:
            targets = next((targets for trigger, targets in TOPICS if trigger in row["query"].lower()), ())
            if targets:
                topic = sum(any(t in docs.get(key, ("", ""))[0]
                                or t in norm(merged[key]["meta"].get("file_path"))
                                for t in targets) for key in top6[:5]) / 5
            singleton = any(key[0] in ("facts", "runbooks") for key in top6[:3])
        identifiers = {}
        for token in set(re.findall(r"[A-Za-z0-9_.]+", row["query"])):
            if not (("_" in token and len(token) > 6) or re.fullmatch(r"\d+\.\d+\.\d+", token)
                    or re.fullmatch(r"[A-Z][A-Z0-9_]{7,}", token)):
                continue
            holders = {key for key, (proj, doc) in docs.items()
                       if key[0] != "codebase" and token.lower() in doc
                       and (not row["project"] or proj == norm(row["project"]))}
            if 1 <= len(holders) <= 8:
                identifiers[token.lower()] = bool(holders.intersection(top6))
        yield (row["query"], row["project"] or None), dict(
            topic=topic, singleton=singleton, identifiers=identifiers, keys=top6,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path)
    parser.add_argument("runs", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    audit = dict(audit_rows(args.audit))
    runs = [json.loads(path.read_text())["queries"] for path in args.runs]
    fields = ("topic", "identifiers", "singleton", "keys")
    rows = []
    for query in zip(*runs, strict=True):
        first = query[0]
        record = {"index": first["index"], "query": first["query"], "project": first["project"]}
        expected = audit[first["query"], first["project"]]
        for field in fields:
            record[field] = [expected[field], *(row[field] for row in query)]
        rows.append(record)
    output = {"columns": ["audit", *(path.name for path in args.runs)], "queries": rows}
    args.output.write_text(json.dumps(output, indent=2) + "\n")


if __name__ == "__main__":
    main()
