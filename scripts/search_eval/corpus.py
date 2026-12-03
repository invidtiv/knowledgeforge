"""Capture and verify the snapshot, and replace the disposable eval corpus."""
import argparse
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
    print(f"Restored {CORPUS}; migrations applied: none")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("capture", "seal", "verify", "reset"))
    args = parser.parse_args()
    {"capture": capture, "seal": seal, "verify": verify, "reset": reset}[args.action]()
