# Search evaluation results

## M0 — baseline gate blocked

The 2026-12-03 audit reconstructed ranking from retrieved candidates. Its reference values are 0.38 on-topic@5 (21 queries), 14/28 identifier recall@6 and 19/26 with a runbook or fact in the top 3. No real-engine baseline has been measured yet. Eval scoring will exclude notes created on or after 2026-12-03.

The installed Chroma Rust backend requires write access during startup. The following reproduction creates an isolated temporary database, seeds a collection and opens it in a fresh process with read-only permissions. It exits 1 with `chromadb.errors.InternalError: error returned from database: (code: 8) attempt to write a readonly database`. The error occurs in Rust bindings initialization, before collection lookup or search.

```bash
/home/bsdev/knowledgeforge/.venv/bin/python - <<'PY'
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import chromadb

with tempfile.TemporaryDirectory() as directory:
    client = chromadb.PersistentClient(path=directory)
    client.create_collection("eval_test").add(
        ids=["example"], documents=["example"], embeddings=[[1.0, 0.0]]
    )
    paths = list(Path(directory).rglob("*"))
    try:
        for path in paths:
            path.chmod(0o500 if path.is_dir() else 0o400)
        os.chmod(directory, 0o500)
        result = subprocess.run(
            [sys.executable, "-c",
             "import chromadb, sys; chromadb.PersistentClient(path=sys.argv[1])",
             directory],
            check=False,
        )
        print(f"Child exit status: {result.returncode}")
    finally:
        os.chmod(directory, 0o700)
        for path in paths:
            path.chmod(0o700 if path.is_dir() else 0o600)
PY
```

Pending review is whether to allow writable, disposable Chroma storage during evaluation while verifying that the frozen source has unchanged file hashes and mtimes. The live services and indexes were untouched.
