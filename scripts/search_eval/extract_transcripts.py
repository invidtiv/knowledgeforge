"""Freeze unique query/project pairs from the audit's exported tool calls."""
import argparse
from functools import lru_cache
import json
from pathlib import Path


@lru_cache
def transcript_dates(path):
    """Recover dates from tool-use or matching tool-result transcript records."""
    uses = {}
    dates = {}
    with Path(path).open(errors="replace") as stream:
        for line in stream:
            if "tool_use" not in line and "tool_result" not in line:
                continue
            row = json.loads(line)
            content = (row.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            timestamp = row.get("timestamp") or ""
            for block in content:
                if not isinstance(block, dict):
                    continue
                if (block.get("type") == "tool_use"
                        and block.get("name", "").endswith("__search_knowledge")):
                    inputs = block.get("input") or {}
                    key = (inputs.get("query"), inputs.get("project") or None)
                    uses[block["id"]] = key
                    if timestamp:
                        dates.setdefault(key, timestamp[:10])
                elif block.get("type") == "tool_result" and timestamp:
                    key = uses.get(block.get("tool_use_id"))
                    if key:
                        dates.setdefault(key, timestamp[:10])
    return dates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("calls", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    queries = {}
    for call in sorted(json.loads(args.calls.read_text()), key=lambda item: item["ts"]):
        if call["tool"] != "search_knowledge":
            continue
        query = call["input"]["query"]
        project = call["input"].get("project") or None
        key = (query, project)
        if key not in queries:
            date = call["ts"][:10] or transcript_dates(call["file"]).get(key)
            queries[key] = {"query": query, "project": project, "source_date": date}
        elif not queries[key]["source_date"] and call["ts"]:
            queries[key]["source_date"] = call["ts"][:10]
    args.output.write_text(json.dumps(list(queries.values()), indent=2) + "\n")


if __name__ == "__main__":
    main()
