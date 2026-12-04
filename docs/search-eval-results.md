# Search evaluation results

## M0 revision 1 — read-only reproduction

The 2026-12-03 audit reconstructed ranking from retrieved candidates. Its reference values are 0.38 on-topic@5 (21 queries), 14/28 identifier recall@6 and 19/26 with a runbook or fact in the top 3. At this point no real-engine baseline had been measured.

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

The planner approved a writable, disposable corpus and checks against the sealed snapshot.

## M0 revision 2 — snapshot, harness and gold set

The harness calls `KnowledgeForgeEngine.search` with the MCP search collection defaults and the audit's six-result limit. It builds the engine normally, including keyword bootstrap, using the worktree configuration and paths within the disposable corpus. It uses the audit's 70 cached embeddings for the configured provider and model. Reported embedding latency is cache lookup time. Search latency includes engine retrieval and ranking. Candidate inspection and metric computation happen outside the measured interval.

The 25 gold queries comprise 15 project-filtered and 10 unfiltered queries. The labels identify 46 relevant notes, give one-line reasons and name the pools that surfaced each note. `--pools` collects up to 20 results from each baseline, keyword-only and vector-only pool. The independent legs use the matching candidates returned by the baseline engine's backing stores, ordered by BM25 or distance. Some pools have fewer than 20 eligible candidates. Gold MRR assigns zero where no labelled note appears in the first six. Gold recall is the macro-average share of labelled notes returned by the given rank.

Scoring excludes 44 entries (26 code chunks, six discoveries and 12 memory cards) from the evaluated collections with `created_at` on or after 2026-12-03. The audit's two additional identifier hits are both `stuck_reports` cases (fixture indices 6 and 7). The two cards in their real or reconstructed top lists were created at 00:31 and 00:55 UTC on December 3. Their exclusion accounts for the two consistent misses against the audit. Run 3 gained one different identifier hit, `durable_deliveries`, which run 4 missed. The real-engine measurements retain the approved cutoff.

The baseline emitted intermittent keyword errors across fresh copies, including SQLite API misuse, tuple-index failures and missing BM25 values. `KeywordIndex` uses one SQLite connection with `check_same_thread=False` for searches submitted concurrently by the engine. An isolated synthetic `KeywordIndex` probe against five collections returned correct rows for 100/100 sequential calls. Twelve threads sharing the same instance returned correct rows for 200/240 calls, incorrect rows for 34 and exceptions for six. The harness preserved the actual behavior and kept stderr from the final two runs, with 35 and 36 keyword warnings respectively.

### Snapshot and isolation

- Rollback backup is `~/.local/share/knowledgeforge/backups/20261203-pre-search-quality`. Both SQLite files were copied via Python's backup API and both integrity checks returned `ok`.
- The sealed manifest covers 39 data files and records path, size, SHA-256 and mtime. The initial SQLite integrity check created two empty WAL files and their shared-memory sidecars. The recorded hashes and mtimes still matched. The four sidecars were removed, and backup SQLite probes now use `mode=ro&immutable=1`. The verifier rejects unexpected files immediately under the snapshot directory.
- `corpus.py reset` verifies the backup, replaces the single writable corpus and copies the sealed data. Phase 0 uses no migrations. Keyword counts before and after each engine construction were identical. The output was `{'codebase': 8052, 'conversations': 24253, 'discoveries': 1, 'documents': 12450, 'facts': 1, 'memory_cards': 2080, 'runbooks': 1}`.
- The resolved data path must equal the designated corpus. The guard checks required database files and rejects symlinks and hard-linked files inside the corpus. Chroma, keyword and registry paths are assigned explicitly inside that directory before engine construction. The runner resolves and rejects report and cache paths within the live data tree.
- The snapshot and corpus each use 939 MiB. The private audit inputs and eval artifacts use roughly 43 MiB. The audit replay, embedding cache, and candidate texts are outside Git.

### Snapshot service operations

`lsof` identified REST and MCP as the two services holding the stores. A planner-owned Claude stdio MCP process also held all three stores from a T3 scope before the planner terminated it. It came from the repo's in-process MCP setup and used the older user config. This is evidence for Phase 5a and 5e.

The snapshot procedure stopped `knowledgeforge-mcp-watchdog.timer`, `knowledgeforge-ingest-queue.timer`, `knowledgeforge-api.service`, and `knowledgeforge-mcp.service`, then started them in reverse order. The ingest-queue and watchdog services were inactive before the copy. The stop/copy/start sequence took 47.1 seconds and REST health reported `ok` 53.8 seconds after the sequence began. The MCP client connected to `http://127.0.0.1:8743/mcp` and returned three search results. Both timers were active with their next run scheduled. Service configuration and unit files were untouched.

### Reproduce

Run from this worktree. The private audit directory contains the preserved audit inputs, including the JSON conversion of the original 70-query embedding cache.

```bash
export PYTHONPATH="$PWD/src"
python=/home/bsdev/knowledgeforge/.venv/bin/python
audit="$HOME/.local/share/knowledgeforge-search-eval-20261203"
"$python" -c 'import knowledgeforge; print(knowledgeforge.__file__)'
"$python" scripts/search_eval/corpus.py reset
"$python" scripts/search_eval/run_eval.py --cache "$audit/embedding-cache.json" --output "$audit/review.json"
"$python" scripts/search_eval/corpus.py verify
"$python" scripts/search_eval/run_eval.py --data-dir "$HOME/.local/share/knowledgeforge" --cache "$audit/embedding-cache.json" --output "$audit/refusal.json"
```

The last command exits 2 with `Refusing data directory /home/bsdev/.local/share/knowledgeforge` before importing the engine. For an independent run, reset the corpus again. Generate a per-query audit comparison with the preserved `analyze.py` and `replay.json` in the trusted audit directory:

```bash
"$python" scripts/search_eval/compare_audit.py "$audit" "$audit/baseline3.json" "$audit/baseline4.json" --output "$audit/per-query-diff.json"
```

### Measured baseline

Both final runs started from a fresh corpus copy with no migrations and used the same embeddings and gold labels. The audit comparison file contains result IDs and metric contributions for every query.

| Measure | Audit reference | Fresh run 3 | Fresh run 4 |
|---|---:|---:|---:|
| On-topic@5 (n=21) | 0.381 | 0.305 | 0.324 |
| Identifier recall@6 (n=28) | 14/28 | 13/28 | 12/28 |
| Fact or runbook in top 3 (n=26) | 19/26 | 18/26 | 18/26 |
| Gold MRR@6 (n=25) | — | 0.341 | 0.303 |
| Gold recall@3 (n=25) | — | 0.327 | 0.307 |
| Gold recall@6 (n=25) | — | 0.347 | 0.327 |
| Queries returning fewer than six (n=70) | — | 4 | 5 |
| Search seconds p50 / p90 | 2.1 / 7.0 live | 0.466 / 0.984 | 0.609 / 1.018 |
| Cached embedding microseconds p50 / p90 | — | 2.10 / 2.58 | 1.85 / 2.99 |

The real-path on-topic scores missed tolerance, identifier recall missed tolerance on run 4, and the two runs yielded different metrics. The singleton metric passed on both runs. Two pre-gold diagnostic runs also disagreed on topic score (0.381 and 0.352) and returned 12/28 identifiers on each run.

The audit exported timestamps for a subset of calls. Fixture extraction recovered the missing dates from matching transcript tool calls or tool results, while preserving the original fixture order and query/project pairs. Every fixture entry has a date from 2026-09-12 through 2026-12-03.

The existing test suite passed 79 tests using `PYTHONPATH="$PWD/src" KNOWLEDGEFORGE_SECRETS_FILE=/dev/null /home/bsdev/knowledgeforge/.venv/bin/python -m pytest -q`.

## M0 revision 3 — baseline of record

The shared keyword connection now uses one lock for reads and transactions. The regression test compares every result row from 240 searches over 12 threads against the expected result for that collection. It passed, as did the full suite (80 tests). The fix is staged for the Phase 1 deployment.

Each corpus reset deletes the entries at or after the cutoff before retrieving candidates. The cutoff removed 26 code chunks, six discoveries and 12 memory cards. Keyword counts went from 8,052 to 8,026 code chunks and from 2,080 to 2,068 memory cards after pruning. Keyword bootstrap made no further changes. The engine initializes the memory registry, but the hybrid search path consumes only vector and keyword results and does not read registry records. The registry copy was therefore left intact.

In Chroma 1.4.1, a native crash occurred while counting the disabled `documents` collection on the disposable corpus. The reset now selects cutoff IDs from copied Chroma SQLite metadata and deletes those IDs through `VectorStore.delete`. It deletes keyword rows through `KeywordIndex.delete_by_ids`. The real search asserts that a pruned key or a result with a post-cutoff creation date cannot appear.

The original 46 gold labels remain grade 2. A second pass over the top 10 baseline and vector-only candidates added 70 grade-1 labels, including 28 memory cards. Gold MRR and recall use grade 2. nDCG@6 uses both grades with gains of three and one respectively. Each gold query's replay row lists unjudged top-three keys for independent review. The harness counts trimmed queries directly from the raw response list.

The reviewer saw 68 of 70 identical result lists in two locked runs. The two differences were at the vector candidate boundary without keyword warnings. Use measured same-code variation as noise when interpreting later comparisons.

| Measure | As shipped, reviewer runs | With lock and cutoff pruning, run 1 | With lock and cutoff pruning, run 2 |
|---|---:|---:|---:|
| On-topic@5 (n=21) | 0.324–0.343 | 0.381 | 0.381 |
| Identifier recall@6 (n=28) | 11–12/28 | 13/28 | 13/28 |
| Fact/runbook in top 3 (n=26) | 17–18/26 | 19/26 | 19/26 |
| Grade-2 gold MRR@6 | 0.290–0.340 | 0.273 | 0.273 |
| Grade-2 gold recall@3 / @6 | 0.307–0.347 / 0.347–0.387 | 0.267 / 0.347 | 0.267 / 0.347 |
| Graded nDCG@6 | — | 0.342 | 0.342 |
| Queries with fewer than six raw results | — | 1 | 1 |
| Cached search seconds p50 / p90 | — | 0.509 / 0.928 | 0.600 / 1.129 |
| Cached embedding microseconds p50 / p90 | — | 1.85 / 2.52 | 1.99 / 3.22 |
| Keyword warnings | 31–36 | 0 | 0 |
| Identical result lists across runs (n=70) | 36 | 69 | 69 |

As-shipped retrieval varied because concurrent FTS queries sometimes failed or returned incorrect rows. With that race fixed, only query 60 differed between the two runs and the aggregate metrics agreed. Compared with the reviewer's first locked run, pruning recovered the `stuck_reports` hit for query 6 by allowing an eligible note to fill the slot. The exact differences are in `rev3-vs-review-locked1.json` in the private audit directory.

For Phase 1's live comparison, the MCP journal from November 8 through the M0 rev 3 check contained five keyword warnings and 83 completed hybrid searches. The live services remain on the pre-fix code.

## M1 — query log

The query log records search surface and tool, effective collections, candidates,
ranked result IDs, score components, leg failures, total engine latency and
embedding time. It records context fetches separately. Retention runs through
the existing ingest-queue entry point. Query log access over HTTP requires a
direct loopback request. The gateway marks forwarded requests, so it needs to
be updated before exposing the new REST route during deployment.

An isolated transport smoke test used real MCP HTTP, MCP stdio and REST
servers with temporary keyword-only data. Each search produced one event
with the correct surface and result ID. The same test checked the internal
A2A surface marker, context logging, pruning via the ingest-queue REST
route and all three CLI commands. Re-run it from the worktree:

```bash
PYTHONPATH="$PWD/src" KNOWLEDGEFORGE_SECRETS_FILE=/dev/null \
  /home/bsdev/knowledgeforge/.venv/bin/python \
  "$HOME/.local/share/knowledgeforge-search-eval-20261203/m1-transport-smoke.py"
```

Live deployment and its warning comparison are pending. The pre-deployment
MCP reference is five keyword failure warnings in 83 hybrid searches since
November 8.

| Measure | M0 baseline of record | M1 |
|---|---:|---:|
| On-topic@5 (n=21) | 0.381 | 0.381 |
| Identifier recall@6 (n=28) | 13/28 | 13/28 |
| Fact/runbook in top 3 (n=26) | 19/26 | 19/26 |
| Gold MRR@6 / recall@3 / recall@6 | 0.273 / 0.267 / 0.347 | 0.273 / 0.267 / 0.347 |
| Graded nDCG@6 | 0.342 | 0.342 |
| Queries with fewer than six raw results | 1 | 1 |
| Cached search seconds p50 / p90 | 0.554 / 1.028 | 0.606 / 0.949 |
| Cached embedding microseconds p50 / p90 | 1.92 / 2.87 | 1.69 / 2.30 |

The fresh-corpus rerun emitted 70 query log rows, zero leg errors and zero
keyword warnings. All 70 result lists matched M0 rev 3 run 1. No migrations
were applied beyond the corpus reset's approved date cutoff. The sealed
39-file snapshot was verified before and after the replay.

The full test suite passed 87 tests with
`PYTHONPATH="$PWD/src" KNOWLEDGEFORGE_SECRETS_FILE=/dev/null /home/bsdev/knowledgeforge/.venv/bin/python -m pytest -q`.

### M1 deployed (2026-12-03)

Local master fast-forwarded to `7ead921` with rollback tag
`pre-search-quality-m1` at `c16410f`. Restart-to-ready intervals were 2.768 s
for the auth gateway, 7.780 s for REST, and 2.613 s for MCP. REST health was
`ok`, both timers were scheduled, and the watcher and station-kit remained
active throughout.

REST and MCP HTTP each returned three results and wrote one event with all
three ranked IDs, as rows 1 and 2. Direct REST query listing returned both
rows. The same request through the gateway returned 403. The database mode
was 0600. The API and MCP journals each had one search, zero keyword warnings
and zero tracebacks since restart, compared with the historical MCP count of
five warnings over 83 searches.

`queries stats --days 1` reported two searches, zero empty responses, zero
failed legs or affected collections, engine latency p50/p90 3.686/10.026 s,
embedding p50/p90 0.559/0.617 s, and context follow-up rate zero. This sample
contains only the two first post-restart probes.

The machine AGENTS.md has no KnowledgeForge service rows. The deploy entry
is in the operational changelog and the service-registry gap is left for
Phase 5g.

## M2 — keyword index parity

The eval corpus was reset, cutoff-pruned and checked with
`knowledgeforge index reconcile --dry-run` before the write run. The
backfill added 559 discovery rows, five facts, two runbooks and 193
conversation rows. There were no orphans in the frozen corpus. A second dry
run reported zero missing IDs and zero orphans in every enabled collection.

The scratch REST API reported `health: ok` and matching vector and keyword
counts for code (8,026), conversations (24,446), discoveries (560), facts (6),
runbooks (3), project overviews (0) and memory cards (2,068). The existing
`collections` response field retains keyword counts.
`collection_parity` supplies both counts and the drift fraction.

Set `KNOWLEDGEFORGE_CONFIG` to an explicit eval YAML before running the
reconcile commands. The private audit directory contains `m2-corpus.yaml`,
which points all three store paths at the disposable corpus. The worktree
root config targets the live directory, and setting only
`KNOWLEDGEFORGE_DATA_DIR` does not override its explicit YAML value.

```bash
export PYTHONPATH="$PWD/src"
export KNOWLEDGEFORGE_SECRETS_FILE=/dev/null
python=/home/bsdev/knowledgeforge/.venv/bin/python
audit="$HOME/.local/share/knowledgeforge-search-eval-20261203"
export KNOWLEDGEFORGE_CONFIG="$audit/m2-corpus.yaml"
"$python" scripts/search_eval/corpus.py reset
"$python" -m knowledgeforge.interfaces.cli index reconcile --dry-run
"$python" -m knowledgeforge.interfaces.cli index reconcile
"$python" -m knowledgeforge.interfaces.cli index reconcile --dry-run
"$python" scripts/search_eval/run_eval.py --cache "$audit/embedding-cache.json" --output "$audit/m2-review.json"
```

| Measure | M0 baseline | M1 | M2 |
|---|---:|---:|---:|
| On-topic@5 (n=21) | 0.381 | 0.381 | 0.543 |
| Identifier recall@6 (n=28) | 13/28 | 13/28 | 27/28 |
| Fact/runbook in top 3 (n=26) | 19/26 | 19/26 | 17/26 |
| Gold MRR@6 | 0.273 | 0.273 | 0.661 |
| Gold recall@3 | 0.267 | 0.267 | 0.607 |
| Gold recall@6 | 0.347 | 0.347 | 0.787 |
| Graded nDCG@6 | 0.342 | 0.342 | 0.624 |
| Queries with fewer than six raw results | 1 | 1 | 1 |
| Cached search seconds p50 / p90 | 0.554 / 1.028 | 0.606 / 0.949 | 0.525 / 0.863 |
| Cached embedding microseconds p50 / p90 | 1.92 / 2.87 | 1.69 / 2.30 | 2.06 / 2.93 |

The ranking formula is unchanged. The parity fix gives the existing keyword
leg 559 more eligible discovery entries in this corpus. The full suite
passed 91 tests, including discovery create, merge, content update,
confirmation, promotion and rejection, semantic replacement and archival,
dry-run reconciliation, startup scope, and REST health transitions.

The discovery merge now updates metadata without resending unchanged
documents. Chroma attempted to use its default embedding model when sent an
unchanged document without an embedding, which could prevent deduplication
in collections with a different embedding dimension. Discovery promotion
uses the existing manager lookup before adding its keyword row.

### Live telemetry on the existing M1 deployment

Four searches since deployment returned results with zero errors for every
leg and collection. Overall engine p50/p90 was 1.231/10.026 s and embedding
p50/p90 was 0.559/0.918 s using nearest-rank percentiles. This sample consists
of two pairs of the same controlled queries.

| Process | First search after restart | First embedding | Repeat search | Repeat embedding |
|---|---:|---:|---:|---:|
| REST | 10.026 s | 0.617 s | 1.231 s | 0.918 s |
| MCP HTTP | 3.686 s | 0.559 s | 1.112 s | 0.515 s |

The warm probes were both below 2 s. The measured cold-versus-warm gap is
in the portion outside embedding. Per-leg timing was unnecessary for this
sample and the specific cold cost has not been measured. Live M2 deployment
and the keyword backfill await approval.

### M2 deployed (2026-12-03)

Main fast-forwarded to `59c696b`, with rollback tag
`pre-search-quality-m2` at `7ead921`. The fresh SQLite backup is
`~/.local/share/knowledgeforge/backups/20261203-pre-m2-backfill/keyword_index.sqlite3`.
Its immutable integrity check returned `ok`; SHA-256 is
`dea1c6a2040561a894a27de269d41864b3932eef599342dc92c3cb8cfcc188d2`.

The live dry run found 566 missing discoveries, five facts, two runbooks,
193 conversations and zero orphans. Backfill ran with no other store
holders. The second dry run reported zero changes; all seven enabled
collections showed parity `ok` and REST health was `ok`. The watchdog and
ingest timers, watcher, REST and MCP were stopped and restored. The gateway
stayed running. Stop through verification took 108.2 s.

MCP stored and immediately found a temporary test discovery. REST rejection
removed its ID from both stores, verified by read-only SQLite checks.
`remote-play TURN coturn relay` returned remote-play discoveries at ranks
two and three. API, MCP and watcher journals contained zero tracebacks and
zero keyword failures since restart.

The first two live post-M2 searches returned results with zero leg errors.
Engine p50/p90 was 0.624/6.199 s and embedding p50/p90 was 0.412/0.858 s.
These are one MCP and one REST probe, in that order. The post-M1 repeat
samples above remain the available warm comparison.

## M3 — global ranking

The scratch corpus was restored from the sealed snapshot, cutoff-pruned,
reconciled to M2 keyword parity and then migrated with
`index normalize-projects`. Metadata-only updates covered 8,026 code
chunks, 24,446 conversation chunks, 554 discoveries, six facts, three
runbooks and 2,068 memory cards. A second dry run reported zero pending
updates. Disabled documents were excluded. Field normalization and
project-filtered code retrieval passed an isolated integration test.

The even-indexed half (12 queries, 21 grade-2 labels) was the only
calibration set. It selected a cosine floor of 0.50, two matched terms,
and vector/keyword weights of 0.45/0.55 with RRF k=60. All 21 available
grade-2 candidates survived the floor on this half. Across the completed
run, all 46 grade-2 labels were retrieved and survived the floor. The
calibration started from (0.45 cosine, 2 terms, 0.55 vector weight),
compared coordinate neighbors by even-half nDCG and MRR subject to
95% floor retention, and kept the current setting on a tie.

| Parameter varied | Lower step | Selected | Upper step |
|---|---:|---:|---:|
| Cosine floor / even nDCG@6 | 0.45 / 0.8353 | 0.50 / 0.8401 | 0.55 / 0.8405 |
| Matched terms / even nDCG@6 | 1 / 0.8353 | 2 / 0.8401 | 3 / 0.8401 |
| Vector weight / even nDCG@6 | 0.35 / 0.8338 | 0.45 / 0.8401 | 0.55 / 0.8369 |

All nine sensitivity checks retained 21/21 eligible grade-2 candidates.
The private `m3-calibration.json` includes MRR and both recall measures
for each step. The held-out metrics were measured only after the values
were selected.

| Measure | M0 | M2 | M3 |
|---|---:|---:|---:|
| On-topic@5 (n=21) | 0.381 | 0.543 | 0.819 |
| Identifier recall@6 (n=28) | 13/28 | 27/28 | 28/28 |
| Fact/runbook in top 3 (n=26) | 19/26 | 17/26 | 0/26 |
| Gold MRR@6 | 0.273 | 0.661 | 0.940 |
| Gold recall@3 | 0.267 | 0.607 | 0.860 |
| Gold recall@6 | 0.347 | 0.787 | 0.960 |
| Gold nDCG@6 | 0.342 | 0.624 | 0.854 |
| Raw trimmed queries | 1 | 1 | 1 |
| Cached search seconds p50 / p90 | 0.554 / 1.028 | 0.525 / 0.863 | 0.427 / 0.717 |

| Gold cohort | MRR@6 | Recall@3 | Recall@6 | nDCG@6 |
|---|---:|---:|---:|---:|
| Even calibration (n=12) | 0.958 | 0.861 | 0.917 | 0.840 |
| Odd held-out (n=13) | 0.923 | 0.859 | 1.000 | 0.867 |
| Overall (n=25) | 0.940 | 0.860 | 0.960 | 0.854 |

Gold values remain preliminary until review. The private
`m3-unjudged.json` lists each unjudged top-three result with fixture index,
query, key and full text. No gold query lost more than two best-answer
ranks against M2. The only decline was query 9, from rank 1 to rank 2.

The trimming gate failed. Query 51 (`project=bschat`) was the only run
below six results and returned none because the frozen corpus supplied
no candidates. Zero queries were observed to shorten due to the plan's
relevance floor. The calibrated ranking was left unchanged after seeing
the full replay.

The first search in a fresh scratch process for the recorded remote-play
TURN query took 2.199 s. Its overlapping vector calls took 0.845–2.026 s,
with discoveries the slowest (2.026 s) and code next (1.886 s).
Global keyword retrieval took 0.050 s and the cached embedding lookup
took 1.81 µs. A repeat took 0.519 s, with vector calls at 0.036–0.450 s
and keyword at 0.014 s. A remote-play discovery ranked first on both
calls. Detailed timings are in the private `m3-cold.json`.

Live since M2 deployment at the M3 check: three searches, zero empty
responses, and zero errors on all legs and collections. Engine p50/p90
was 1.369/6.199 s and embedding p50/p90 was 0.722/0.858 s. M3 has not
been deployed.

To reproduce revision 1 at `ab78498`, use the same explicit eval config and
reset/reconcile steps from M2. Then run:

```bash
"$python" -m knowledgeforge.interfaces.cli index normalize-projects --dry-run
"$python" -m knowledgeforge.interfaces.cli index normalize-projects
"$python" -m knowledgeforge.interfaces.cli index normalize-projects --dry-run
"$python" scripts/search_eval/run_eval.py --calibrate --cache "$audit/embedding-cache.json" --output "$audit/m3-calibration.json"
"$python" scripts/search_eval/run_eval.py --cache "$audit/embedding-cache.json" --output "$audit/m3-final.json" --unjudged "$audit/m3-unjudged.json"
```

Final verification after guarding malformed legacy keyword metadata passed
96 tests. A second full replay reproduced all aggregate quality metrics
and the trimming miss. Its search p50/p90 was 0.395/0.779 s with embedding
cache p50/p90 1.95/2.47 µs and zero failed legs. The output is
`m3-final-verified.json`.

## M3 revision 2 — informative lexical evidence and adjudication

The planner graded the 12 unjudged top-three results from revision 1.
The fixture adds those judgments with `judged_by: planner`: one grade 2,
ten grade 1 and one grade 0. No new evaluation labels were inferred from
the revision 2 outputs. The original 46 grade-2 notes and the new
grade-2 note all survived the revision 2 floor.

The initial revision 2 candidate divided by rare-term IDF mass alone.
It passed all 10 even probes, then returned 11 results across two vague
odd probes, both at medium confidence. Ordinary terms were omitted from
the denominator, so a single unusual word could contribute 100% of
the mass. The corrected measure divides matched rare-term IDF by the
full query's IDF mass. It was recalibrated only on the even probes and
even gold queries. Final settings are a 1% document-frequency limit
(with an eight-document minimum) and 25% of total IDF mass. The cosine
threshold and fusion settings are unchanged. Identical normalized
content now collapses across files.

At the selected setting, the even negative probes returned zero and all
22 even grade-2 notes survived. Both objectives held with a rarity limit
of 0.5%, and keeping 1% while reducing coverage to 15% produced 1.8
results per even probe with a maximum of six. The full calibration grid
and the two additional lower neighbors are in
`m3-floor-final-calibration.json` and `m3-floor-final-lower-neighbors.json`.
Thresholds were frozen before the final split was scored.

| No-answer probes | Revision 1 mean / max | Revision 2 mean / max | Revision 2 confidence |
|---|---:|---:|---|
| Even calibration (n=10) | 2.4 / 6 | 0 / 0 | 10 low |
| Odd held-out (n=10) | 2.3 / 6 | 0 / 0 | 10 low |
| Overall (n=20) | 2.35 / 6 | 0 / 0 | 20 low |

| Measure | M3 revision 1, rejudged | M3 revision 2 |
|---|---:|---:|
| On-topic@5 (105 fixed slots) | 86/105 (0.819) | 83/105 (0.790) |
| Identifier recall@6 | 28/28 | 28/28 |
| Fact/runbook in top 3 | 0/26 | 0/26 |
| Gold MRR@6 | 0.960 | 0.960 |
| Gold recall@3 | 0.867 | 0.867 |
| Gold recall@6 | 0.967 | 0.967 |
| Graded nDCG@6 | 0.889 | 0.885 |
| Real-query result slots filled | 414/420 | 400/420 |
| Real queries returning fewer than six | 1 | 6 |
| Search seconds p50 / p90 | 0.413 / 0.740 | 0.380 / 0.599 |

| Rejudged M3 revision 2 cohort | MRR@6 | Recall@3 | Recall@6 | nDCG@6 |
|---|---:|---:|---:|---:|
| Even (n=12) | 1.000 | 0.875 | 0.931 | 0.886 |
| Odd (n=13) | 0.923 | 0.859 | 1.000 | 0.885 |

The fixed-slot on-topic gate missed by one topical slot. Only queries 2
and 64 changed their on-topic count, losing one and two topical results
respectively. Across the 101 returned top-five slots for applicable
queries, 83 were topical. This diagnostic leaves the specified 105-slot
gate unchanged. Thresholds were left unchanged after seeing the final
results.

The private comparison file `m3-rev2-dropped.json` records 46 removed
real-query results and 47 removed no-answer results, including their
query, key, cosine, matched terms and text. The real-query lists gained
32 replacement results, for a net reduction of 14 slots. All results
listed as removed were absent from the revised lists before applying
the rank-score minimum and duplicate collapse.

The 100-test suite passed, including rank-score threshold behavior,
content deduplication, full-query IDF coverage and per-collection
attribution of global keyword failures. The full replay had zero
failed legs and cached embedding p50/p90 of 1.90/2.41 µs. The frozen
snapshot manifest matched after the eval. No revision 2 live changes
were made. Live since M2 at this check: three searches, no empty
responses, no failed legs or collections, engine p50/p90 1.369/6.199 s,
embedding p50/p90 0.722/0.858 s.

For revision 2, reset the frozen corpus, run the M2 reconcile and M3
`index normalize-projects` migrations with the explicit eval config,
then run the commands below. The private cache contains the configured
provider's 1,536-dimensional embeddings for all 90 queries.

```bash
"$python" scripts/search_eval/floor_eval.py --calibrate --cache "$audit/emb-cache-m3-negatives.json" --output "$audit/m3-floor-final-calibration.json"
"$python" scripts/search_eval/floor_eval.py --cache "$audit/emb-cache-m3-negatives.json" --output "$audit/m3-floor-after.json"
"$python" "$audit/m3-rev2-compare.py"
"$python" scripts/search_eval/run_eval.py --cache "$audit/emb-cache-m3-negatives.json" --output "$audit/m3-rev2-final-verified.json"
```

### Approved on-topic denominator correction

The M3 reviewer accepted revision 2 after checking the dropped notes.
The project-match proxy counted the lost same-project, different-subject
notes as topical. Dividing by returned slots measures precision when the
floor leaves slots empty. The fixed-slot measure remains alongside it.

| Milestone | On-topic among returned top five | On-topic over fixed slots |
|---|---:|---:|
| M0 baseline | 40/105 (0.381) | 40/105 (0.381) |
| M1 | 40/105 (0.381) | 40/105 (0.381) |
| M2 | 57/105 (0.543) | 57/105 (0.543) |
| M3 revision 1 | 86/105 (0.819) | 86/105 (0.819) |
| M3 revision 2 | 83/101 (0.822) | 83/105 (0.790) |

### M3 deployed (2026-12-03)

Main fast-forwarded to `e428472`, with rollback tag
`pre-search-quality-m3` at `59c696b`. The 939 MiB
`~/.local/share/knowledgeforge/backups/20261203-pre-m3-normalize/`
backup contains Chroma and the keyword backup made through SQLite's backup
API. The 38-file manifest verified and the immutable keyword integrity
check passed. Metadata-only updates covered 35,148 entries (8,052 code,
24,446 conversations, 561 discoveries with project metadata, six facts,
three runbooks and 2,080 cards). The post-migration normalization and
parity dry runs were both zero.

The stop-to-verified interval was 82.8 s. REST health and all seven
collection parity checks passed. REST returned a remote-play discovery at
rank 1 for the TURN query, a FillMap identifier holder in the top three,
and three project-filtered SentryOG code results. Both no-answer probes
returned zero at low confidence. MCP returned its existing list with
three snippets. REST, MCP and watcher journals contained no tracebacks
or search warnings.

The initial live sample was six probes, two intentionally empty, zero
failed legs or collections, engine p50/p90 1.036/2.944 s and embedding
p50/p90 0.485/0.743 s. Use the private timestamp file `m3-real-since` to
exclude this probe window from the M4 live result-count and zero-result
watch.

## M4 — search payload and context references

MCP returns `confidence`, `note` and `results` in that order. The
enriched REST search-knowledge route still returns a list. Isolated
contract tests cover a complete 1,500-character discovery in one
MCP call, full note context for discovery and semantic refs, memory
body and why, exact file ranges, an unknown project's three suggestions,
and the MCP budget. The full suite passed 107 tests.

The fresh eval corpus was cutoff-pruned, reconciled, and given the M3
project-metadata normalization. No configured aliases were applied.
The 70-query real-engine replay had all 70 ordered result lists identical
to M3 rev 2. A separate replay through the FastMCP tool dispatch kept all
400 results. MCP text sizes were 10,214.5 characters median and 14,000
maximum. Before budgeting, the largest serialized response measured
14,812 characters. The budget shortens lower-ranked previews first.
All 20 no-answer probes remained empty with low confidence.

| Measure | M3 revision 2 | M4 |
|---|---:|---:|
| On-topic among returned top five | 83/101 (0.822) | 83/101 (0.822) |
| On-topic over fixed slots | 83/105 (0.790) | 83/105 (0.790) |
| Identifier recall@6 | 28/28 | 28/28 |
| Fact/runbook in top 3 | 0/26 | 0/26 |
| Gold MRR@6 / recall@3 / recall@6 | 0.960 / 0.867 / 0.967 | 0.960 / 0.867 / 0.967 |
| Graded nDCG@6 | 0.885 | 0.885 |
| Trimmed queries / available slots | 6 / 400 of 420 | 6 / 400 of 420 |
| Cached engine seconds p50 / p90 | 0.380 / 0.599 | 0.337 / 0.621 |
| Cached embedding microseconds p50 / p90 | 1.90 / 2.41 | 2.22 / 2.63 |

The D3 drafts include 216 observed spellings with registry and vector
counts, proposed aliases, and tracked-source estimates for current and
candidate paths. The working proposal is 23,201 code chunks after
selecting the nested remote-play app repository, with the proportional
Phase 5b gate of approximately 230 MB. The TailAgent identity row and
the real alias map await owner review. Alias migration plumbing was
exercised only on synthetic temporary test data, including a refusal
before writes on a memory deduplication collision.

Live since M3: nine manual probes, three deliberately empty,
zero failed legs or collections, engine p50/p90 1.155/2.944 s,
embedding p50/p90 0.555/0.743 s. There were no identifiable real
agent searches after excluding our deployment probe window and the
reviewer's three probes (query log IDs 14–16). The first-50 watch
remains open. No M4 live changes were made.

From the worktree, use the M3 revision 2 reset and migration sequence.
Use the private audit directory for the two replay commands:

```bash
export PYTHONPATH="$PWD/src:$PWD/scripts/search_eval"
python=/home/bsdev/knowledgeforge/.venv/bin/python
audit="$HOME/.local/share/knowledgeforge-search-eval-20261203"
"$python" scripts/search_eval/run_eval.py --cache "$audit/emb-cache-m3-negatives.json" --output "$audit/m4-ranked.json"
"$python" "$audit/m4-payload-eval.py"
```

### M4 deployed (2026-12-03)

Main fast-forwarded to `f451d00`, with rollback tag
`pre-search-quality-m4` at `e428472`. The final four payload changes
add truncation flags, optional context start lines, fuller tool schemas,
and three-decimal cosine values. The test suite passed 107 tests. The
70-query FastMCP payload replay retained 400 results with 10,294 median
and 13,999 maximum text characters, and all 20 no-answer probes remained
empty and low confidence.

No data migration ran, no new backup was required, and the approved
deployment left project aliases empty. The watchdog timer was paused and
restored around the API and MCP restart. Pause through verification took
17.7 s. Health and all seven parity checks passed. MCP returned an ordered
object with truncation flags, and a discovery ref fetched a complete
2,039-character note without a start line. REST returned its list.
Unknown-project and no-answer notes appeared. The MCP context fetch was
recorded in `context_fetches`.

The four live smoke searches included two intentionally empty probes.
The API and MCP journals had no tracebacks or search warnings. Engine
p50/p90 was 1.023/7.407 s with embedding at 0.446/0.620 s and zero failed
legs. There were no eligible real-agent queries after excluding the
known deployment and reviewer probes.

## M5a/5e — API-backed MCP and configuration

The worktree switches both MCP transports to the loopback API adapter.
The [tool-to-route table](operations.md#mcp-api-backend-phase-5a5e)
covers all 22 tools, exercised through MCP dispatch and the REST
application with a temporary store. OB1 network calls were mocked.
The explicit engine backend and unreachable-API error passed their
regression checks. REST still returns a list. A gateway-marked request
cannot access either new internal route or impersonate an MCP surface.
The complete suite passed 110 tests, with four Starlette TestClient
timeout deprecation warnings from the route-coverage test.

Reset the corpus before replay and record the cutoff prune, keyword
reconcile and project metadata normalization. No aliases or rebuilds
were applied. The frozen manifest verified all 39 files.

```bash
export PYTHONPATH="$PWD/src:$PWD/scripts/search_eval"
export KNOWLEDGEFORGE_SECRETS_FILE=/dev/null
python=/home/bsdev/knowledgeforge/.venv/bin/python
audit="$HOME/.local/share/knowledgeforge-search-eval-20261203"
export KNOWLEDGEFORGE_CONFIG="$audit/m2-corpus.yaml"
"$python" scripts/search_eval/corpus.py reset
"$python" -m knowledgeforge.interfaces.cli index reconcile
"$python" -m knowledgeforge.interfaces.cli index normalize-projects
"$python" scripts/search_eval/run_eval.py --cache "$audit/emb-cache-m3-negatives.json" --output "$audit/m5a-ranked.json"
"$python" "$audit/m5a-hop.py"
"$python" -m pytest -q
```

| Measure | M0 baseline | M4 | M5a/5e |
|---|---:|---:|---:|
| On-topic share of returned top five | 0.381 | 0.822 | 0.822 |
| On-topic share of fixed top-five slots | 0.381 | 0.790 | 0.790 |
| Identifier recall@6 | 13/28 | 28/28 | 28/28 |
| Fact/runbook in top 3 | 19/26 | 0/26 | 0/26 |
| Gold MRR@6 | 0.273 | 0.960 | 0.960 |
| Gold recall@3 | 0.267 | 0.867 | 0.867 |
| Gold recall@6 | 0.347 | 0.967 | 0.967 |
| Graded nDCG@6 | 0.342 | 0.885 | 0.885 |
| Trimmed queries | 1/70 | 6/70 | 6/70 |
| Cached search time p50/p90 (s) | about 0.5–0.6/0.8–1.1 | see M4 | 0.318/0.523 |

All 70 ranked key sequences matched M4. The replay returned 400 of 420
slots and logged zero failed legs. Cached embedding lookup took
0.002/0.003 ms p50/p90.

The live log since M4 deploy has six searches, all known probes
(IDs 17–22), with three intentionally empty and zero failed legs.
Engine p50/p90 was 0.955/7.407 s and embedding p50/p90 was
0.472/0.654 s, using nearest rank. The first-50 real-query check has
no eligible rows after excluding the M3 and M4 verification windows
and reviewer IDs 14–16 and 21–22. Live `lsof` still reports two Chroma
holders, API and MCP. The tracked unit drop-in and repository configuration
are ready for review. The live switch, config archival and machine
records await GO.

### Loopback hop measurement

One API process at port 18742 opened the corpus. A separate MCP HTTP
process at 18743 forwarded requests to it. While both listeners were
active, `lsof -w -Fpc "$HOME/.local/share/knowledgeforge/search-quality-eval-corpus/chromadb/chroma.sqlite3"`
showed only the API PID (2800166). The new MCP PID (2800167) held none
of the vector database descriptors.

Alternating REST-first and MCP-first order across 70 paired queries
after one warm-up per route yielded 70 identical ordered ref lists and
confidence values. All 20 no-answer MCP calls returned an empty list and
low confidence. End-to-end p50/p90 was 384/621 ms through REST and
424/789 ms through MCP HTTP. The paired raw differences were 4/319 ms.
Subtracting the recorded engine time separately for each call gave
paired MCP overhead of 36/194 ms p50/p90. That includes MCP framing,
serialization and local scheduling as well as the extra HTTP request.
The scratch client opens a fresh incoming MCP TCP connection per
request. The in-process MCP-to-API client pools connections.

See `m5a-hop.json`, `m5a-hop-decomposed.json` and disposable query-log
event IDs 336–497. The first two scratch runs lost an MCP HTTP connection
before the full replay completed. The third completed with both services
exiting cleanly. The disconnect cause is unconfirmed.

### M5a/5e revision 2

The fresh reset, keyword reconcile and project normalization produced
70/70 ranked lists identical to M4. All quality measures in the table
above held. Cached search p50/p90 was 0.307/0.458 s, with embedding
lookup p50/p90 at 0.002/0.002 ms. The 39-file snapshot verified after
the replay. The full suite passed 115 tests with four Starlette
TestClient timeout deprecation warnings. A five-second delayed write
left REST search within 0.5 s of its isolated time and health under
300 ms. The mixed REST concurrency test preserved discovery and card
parity and logged zero failed legs. Against the previous registry
class at `31e3144`, the shared-connection test failed with
`sqlite3.OperationalError: cannot start a transaction within a transaction`.

| Shared state | Concurrency protection |
|---|---|
| Engine and configuration | Initialized in a worker during API lifespan. Runtime settings are read-only. Request-local search events and ranking state are independent. |
| Keyword index | Existing lock guards the shared SQLite connection. |
| Memory registry | A reentrant lock guards every use of its shared SQLite connection, including deduplication and status read-modify-write. |
| Chroma | Existing store lock guards lazy client and collection setup. Chroma handles concurrent operations in one process. API mutations share one write gate. Metadata inventory uses short-lived read-only SQLite connections. |
| Discovery manager and promoter | Request-local records. The API write gate spans deduplication, vector/keyword changes, and vault promotion. |
| Code and Obsidian parsers, metadata enricher | Shared parser caches are used by serialized ingestion. Enrichment requests use request-local network state. |
| Embedder and answer synthesis | API-backed embedding requests use per-call HTTPX requests. Local model loading and encoding share a separate lock. Answer synthesis snapshots cards with the registry lock and releases it before network I/O. |
| Query log | Per-operation SQLite connections. A short writer lock guards initialization and telemetry appends. WAL serves concurrent readers. |
| Ingest queue | REST queue writes share the API write gate. The queue retains its on-disk maintenance marker. Status only reads; atomic replacement prevents partial JSON reads. Direct maintenance still requires quiescing API owners. |
| OB1 | Per-request clients. Import shares the local write gate. Export reads the local store and writes to the remote destination. |

The asynchronous write gate runs before entering the worker pool.
Waiting writes consume no worker threads. Health uses its own worker
and never acquires the API write gate. Startup reconciliation happens
before the API admits requests. Direct reconciliation remains an
offline CLI command.

Run the prior section's commands with `m5a-rev2-ranked.json` and replace
`m5a-hop.py` with `m5a-rev2-hop.py`. The latter runs
`m5a-soak.py "$PWD"` against scratch ports 18742/18743 after the paired
benchmark and uses the watchdog-safe `python -c` launch. Evidence is in
the private audit directory, `m5a-rev2-hop.stdout` and
`m5a-rev2-services.log`.

| Scratch test | Planner at 31e3144 | Revision 2 |
|---|---:|---:|
| Eight REST searches, sequential sum | 1.87 s | 2.29 s |
| Eight REST searches, parallel wall | 2.95 s | 1.77 s |
| Health under 12 REST searches, median / max | 127 / 1,600 ms | 107 / 1,192 ms |
| One MCP session, p50 / p90 | 305 / 470 ms | 357 / 589 ms |
| Four MCP sessions, p50 / p90 | 1,144 / 1,607 ms | 1,300 / 1,906 ms |

The MCP soak completed 150/150 sequential and 300/300 concurrent-session
calls with no MCP or REST errors. The paired replay returned identical
ordered refs and confidence on all 70 queries. All 20 no-answer probes
returned empty / low. End-to-end p50/p90 was 291/510 ms on REST and
350/547 ms on MCP HTTP. While both listeners were active, only scratch
API PID 2897466 held the vector store.

Four-session MCP latency did not improve. The installed FastMCP
`FuncMetadata.call_fn_with_arg_validation` calls synchronous tools
inline. With a two-second synthetic ingest response, the direct scratch
HTTP search completed in 27 ms and a second MCP session's search
waited 2,064 ms. Reproduce with `"$python" "$audit/m5a-mcp-blocking-probe.py"`.
The same head-of-line blocking therefore remains at MCP dispatch.
The prior disconnected benchmarks were watchdog kills, confirmed by its
journal for both PIDs. No live changes were made.

## M4b — approved project aliases, blocked on the frozen corpus

The 65-key case-folded map uses `TailAgent` as canonical. The approved
config draft is in the private audit directory as
`m4b-approved-config.patch`, outside the active deploy branch.
`m4b-alias-counts.md` records the registry, vector and keyword counts
by observed spelling. The corpus was reset, cutoff-pruned, reconciled
and project-normalized before the alias migration.

Dry run and apply both counted 494 registry rows, 5,019 vector rows
(3,676 conversations, 80 discoveries, 2 facts and 1,261 memory cards)
and 5,777 keyword rows. A second dry run was zero throughout. Search
under each former TailAgent spelling returned the same ordered card
IDs. Targeted searches filtered by `agent-bridge-II` retrieved an
anchor record from each of the three pre-migration spellings. The
anchor check uses the stored record's vector. The quality replay uses
the existing query embedding cache.

The distinct registry/vector spelling count moved from 216 to 155
against 154 expected. The one residual spelling is `WellnessReach AI`
on 12 vectors in the disabled `documents` collection. The migration
intentionally excludes disabled vector collections. These rows had
zero remaining keyword and registry occurrences.

| Quality measure | M5a rev 2 | M4b |
|---|---:|---:|
| On-topic share returned / fixed top five | 0.822 / 0.790 | 0.822 / 0.790 |
| Identifier recall@6 | 28/28 | 28/28 |
| Fact/runbook in top 3 | 0/26 | 0/26 |
| Gold MRR@6 | 0.960 | 0.880 |
| Gold recall@3 | 0.867 | 0.747 |
| Gold recall@6 | 0.967 | 0.840 |
| nDCG@6 | 0.885 | 0.764 |
| Trimmed queries / returned slots | 6 / 400 | 6 / 400 |
| No-answer probes empty and low | 20/20 | 20/20 |
| Cached search time p50/p90 (s) | 0.307 / 0.458 | 0.351 / 0.621 |

Thirty ranked lists changed, all filtered to `fill-map`. The top three
changed on 22 of those. Across the 33 fill-map queries, discoveries
increased from 126 to 180 slots and cards fell from 72 to 18.
Grade-2 ranks changed for fixture indices 8, 9, 17, 26 and 27.
The exact per-query lists are in `m4b-ranking-diff.json`.
Both the ranking gate and the full-inventory count gate missed.
No alias row was removed or altered to improve the score. No live
change was made.

To reproduce, use the standard Phase 5 reset, reconcile and normalize
commands, apply `m4b-approved-config.patch` to the worktree and set
`KNOWLEDGEFORGE_CONFIG="$audit/m4b-corpus.yaml"` for the migration.
Then run:

```bash
"$python" "$audit/m4b-inventory.py" before
"$python" -m knowledgeforge.interfaces.cli index migrate-aliases
"$python" -m knowledgeforge.interfaces.cli index migrate-aliases --apply
"$python" -m knowledgeforge.interfaces.cli index migrate-aliases
"$python" "$audit/m4b-inventory.py" after
"$python" scripts/search_eval/run_eval.py --cache "$audit/emb-cache-m3-negatives.json" --output "$audit/m4b-ranked.json"
"$python" scripts/search_eval/floor_eval.py --cache "$audit/emb-cache-m3-negatives.json" --output "$audit/m4b-negatives.json"
```

The snapshot verified all 39 files after both the real and no-answer
replays.

### M5a/5e revision 3

FastMCP dispatches tool bodies into an eight-worker limit. The pooled
HTTPX client admits eight concurrent connections. The embedded engine
backend serializes tool bodies with its own lock. The 22 client-visible
tool definitions matched the pre-threading snapshot byte for byte,
including input and return schemas. The full suite passed 118 tests with
the same four TestClient warnings.

The scratch two-session probe used a two-second ingest. The second MCP
session's search completed in 36.6 ms while ingest was in flight. Its
warm standalone calls took 34.2 and 25.5 ms. Before the fix, the same
synthetic ingest delayed the MCP search by 2,064 ms. Inline dispatch
also exists in the current live MCP implementation and predates the
API backend.

| Scratch measurement | Revision 2 | Revision 3 |
|---|---:|---:|
| Eight REST searches, sequential / parallel wall | 2.29 / 1.77 s | 2.30 / 2.15 s |
| Health under 12 REST searches, median / max | 107 / 1,192 ms | 124 / 1,957 ms |
| One MCP session, p50 / p90 | 357 / 589 ms | 452 / 829 ms |
| Four MCP sessions, p50 / p90 | 1,300 / 1,906 ms | 1,300 / 2,180 ms |

All 450 soak calls passed. Client p50/p90 includes 331/580 ms of
engine latency with one session and 860/1,567 ms with four sessions,
when measured independently at the engine. The API log shows up to
four overlapping engine calls, compared with one in the single-session
cohort. The wall-clock tail under four sessions remains. The slowest
health sample spent 1,917 ms in the parity handler, including 1,719 ms
in keyword counts and 197 ms in vector metadata counts. The whole
API request took 1,924 ms. Worker-pool queuing accounts for at most
the 7 ms before and after the handler inside the API.

The frozen corpus was reset, cutoff-pruned, reconciled, then normalized
without M4b. All 70 ranked lists matched M4. The paired HTTP replay
returned identical ordered refs and confidence on all 70 queries.
All 20 no-answer queries returned empty / low. Cached engine p50/p90
was 0.342/0.531 s and embedding lookup was 0.002/0.003 ms.
The snapshot verified all 39 files. As before, only the scratch API
PID (2973258) held Chroma while MCP (2973259) accepted calls. REST and
MCP logs contained no failures.

Use the revision 2 commands with `m5a-rev3-ranked.json` and
`m5a-rev3-hop.py`. The latter runs the planner's soak with added health
timing and produces `m5a-rev3-hop.stdout`, `m5a-rev3-services.log` and
`m5a-rev3-hop.json` in the audit directory. Run the separate synthetic
probe with `"$python" "$audit/m5a-rev3-mcp-blocking-probe.py"`.
No live changes were made.

### M5a/5e deployed (2026-12-03)

Live `master` fast-forwarded to `fc80adf`. Changes after the reviewed
`34dad97` were documentation only. The rollback tag
`pre-search-quality-m5a` points to `f451d00`. The two restarts took
3 s each through API health and MCP listener readiness. The watchdog
timer was paused and restored. The gateway, watcher, station kit and
ingest timer continued running.

Installed the MCP systemd drop-in for the loopback API URL and the
repository config. The old user config is now a symlink to the
repository config. The retained copy is
`~/.config/knowledgeforge/config.yaml.bak-20261203-pre-m5a`.
No index migration ran. The disabled, inactive MCP Tailscale service
is a candidate for owner removal.

API PID 3051569 held all three stores. MCP HTTP PID 3052106 and the
repo-configured stdio test process held none. Both transports returned
the search object. The HTTP tool stored a marked test discovery.
Its unique token was immediately searchable. Deleting its ID removed
it from both stores, and health and all seven parities passed. A
SentryOG code search returned three code vector hits with similarities
0.573, 0.503 and 0.515. The next watcher ingest completed at
17:10:37.149 CET. The new API and MCP processes logged no errors or
tracebacks. The outgoing MCP process logged six ASGI incomplete
response messages during shutdown.

The seven-day vector-error watch starts at 2026-12-03 16:09:31 UTC.
The six cutover probes (IDs 24–29) include four `mcp-http`, one
`mcp-stdio` and one `rest`. One extra probe used the unsupported
`code` collection spelling and was empty. There were no failed
legs. Engine p50/p90 was 2.269/14.444 s, and embedding p50/p90 was
0.573/0.750 s. The remaining nonempty searches after the first had
engine p50/p90 1.049/4.224 s. The cutover probe window and the
planner's post-deploy soak are excluded from the real-agent watch.


## M3 hotfix — project-filtered vector fallback

A failed project-filtered vector leg retries once with the project
predicate removed, keeping the other filters and using
`max(max_results * 20, 100)` candidates. The original error remains in
the query log with `fallback: unfiltered`. The retry filters candidates
using their project metadata before fusion. The relevance floor is
unchanged.

On the frozen corpus, all 70 original ranked lists and quality
measures matched M4. The eight additional fixture queries have no gold
labels. All seven vector-backed probes returned memory cards with
cosine similarities, and every new probe recorded the fallback
marker. The `supabase-admin` sentinel had six raw BM25 card candidates
and returned no results. Its top card matched all nine terms, but
only `recreate` was informative. Its IDF share was 0.181 against the
0.25 threshold. In the absence of a vector, the floor can reject a
card that matches every term when the terms occur widely in the
corpus. The sentinel should return cards with similarities and no
fallback marker after repair.

The full suite passed 119 tests with four existing TestClient
deprecation warnings. The 39-file snapshot verified after the replay.
Reproduce by resetting the frozen corpus, reconciling and normalizing
project metadata, then running the standard evaluator with
`emb-cache-hotfix.json` and `hotfix-ranked.json`. The private audit
script `hotfix-check.py` compares the original 70 and logs the eight
memory-card probes by project.

Chroma 1.4.1 embedding gets isolated 63 missing vectors among the ten
failing card filters. Two of the six records moved by the proposed
fill-map aliases already lacked embeddings. This accounts for the
post-migration failure with a single store owner and leaves M4b held
until data repair and replay.

### M3 hotfix deployed (2026-12-03)

Live `master` fast-forwarded to `72a51b1`. Rollback tag
`pre-search-quality-hotfix-m3` points to `fc80adf`. The API reached
healthy in eight seconds, with the watchdog paused and restored.
MCP stayed running. API PID 3204665 remained the sole store holder.
A WellnessReachAI memory-card search returned six vector-backed hits
and logged the recovered vector error in REST query-log row 295
(4.432 s search, 0.955 s embedding). No data migration ran.

For the real-agent watch, exclude the M5a review soak at 16:12–16:15
UTC, live vector diagnostics at IDs 104–293, and hotfix verifier
searches at IDs 295–476. Pre-cutover row 23 records a genuine
memory-card vector failure. After the hotfix, the independent probe
saw the fallback only on the ten known memory-card project filters.

### M3 memory-card repair trial

Embedding gets in Chroma 1.4.1 confirmed 63 missing vectors among
2,068 memory cards. Every code (8,026), conversation (24,446),
discovery (560), fact (6) and runbook (3) vector was fetchable.
Project overviews were empty. Every affected card had an intact
stored document, a registry row with matching project, body and status,
and a search-eligible status.

The trial re-embedded the 63 stored documents, exactly byte-equal to
their registry cards' `to_embedding_text()` output. It used the
application's existing credential loader and configured OpenRouter
`openai/text-embedding-3-small` document embedder in four batches.
The cached vectors and the source-text fingerprint remain in the
private audit directory. The 43,586 characters cost less than one
cent at OpenRouter's listed $0.02 per million input tokens.

A whole upsert with the same IDs, documents and metadata repaired
all 63 vectors. A fresh Chroma client fetched every vector and queried
all 90 card project filters without an error, up from 80 of 90.
The Supabase Admin sentinel returned one result with cosine 0.763 and
no fallback marker. The registry and keyword index needed no changes.
The only ranked-list change in the original 70 was query 68:
repaired card `memory_mem_02c85d0bd245627007506da1` entered at rank 3.
Returned/fixed on-topic shares changed from 0.822/0.790 to
0.812/0.781. Identifier recall, fact/runbook placement, gold metrics,
trimmed queries and returned slot count all matched M4. The snapshot
manifest verified all 39 files.

The private audit directory contains `m4b-repair-trial.py`, the before
and after inventories, `m4b-repair-text-proof.json`,
`m4b-repair-after.json`, `m4b-repaired-ranked.json` and
`m4b-repair-ranking-diff.json`. The live repair remains held.

### M3 repair deployed (2026-12-03)

Live `master` fast-forwarded to `09944d8`, with rollback tag
`pre-search-quality-repair` at `72a51b1`. Both attempts matched the
63 dry-run IDs and document hashes, repaired all 63, and passed the
full offline inventory. The first attempt restored its backup because
the verifier asserted a fixed project count of 90. Live had one
additional project value, `ci.local active directory`, and the assertion
stopped before testing any filter. The corrected verifier exercised
all 91 live project values on the restored API, with fallback on
exactly the ten known broken filters, before the retry.

The retry took 67 seconds from stopping the API to readiness.
The Chroma backups are
`~/.local/share/knowledgeforge/backups/20261203-pre-vector-repair/`
and `~/.local/share/knowledgeforge/backups/20261203-pre-vector-repair-2/`.
The retry uses the second backup for rollback. Both manifests verified,
and the keyword and registry hashes stayed unchanged across the
offline operation. MCP stayed running. API PID 3352708 remained the
sole holder after restart. Health, seven parities and the journals
were clean.

All 91 filtered searches (rows 671–761) had zero vector errors and
no fallback markers. The Supabase Admin sentinel returned cosine
0.763 (row 762). An unfiltered search and a fill-map search each
returned six results (rows 763–764). Exclude the prior restored-state
preflight rows 486–670 and these repair probes from the real-agent
watch. The fallback stays available for future errors. The repaired
baseline scratch trace found zero floor-rejected all-term candidates
across the 77 fixture queries with at least five terms.


### M3 repair revision 2

The offline commands do not initialize the keyword index or registry.
Both refuse to open Chroma when the configured API port is reachable.

```bash
knowledgeforge index repair-vectors --dry-run
knowledgeforge index repair-vectors --apply
knowledgeforge index check-vectors
```

Omitting `--apply` previews IDs, project names and stored document
hashes. The scan narrows Chroma's missing-ID error to individual IDs
and propagates unrelated failures. Apply obtains the configured
embeddings before writing, upserts whole original records with their
same IDs, and re-fetches repaired IDs. Repeat apply selects only
remaining missing vectors. It does not open disabled or keyword-only
collections.

The current application constructs embeddings before sending each
new record to Chroma, and the Chroma add and upsert calls supply
document, metadata and embedding together. The memory-card path
writes its SQLite registry row first, so an embedding failure can
leave a registry-only card. That failure does not create a Chroma
metadata row without a vector. Multi-batch operations have no
cross-store transaction, and this analysis cannot rule out partial
persistence inside Chroma. The three historical creation dates
identify affected import batches without proving a specific internal
failure mechanism.

The planner judged the restored card on query 68 grade 0 and accepted
the one-slot change. The repaired reference is 0.812 returned
top-five on-topic and 0.781 fixed-slot. Review-only judgments do not
change the denominator of the 25 gold queries.

## M4b revision 2 — aliases after vector repair

The corpus was reset, cutoff-pruned, reconciled, normalized, and
repaired before the baseline replay and alias migration. The repair
used the previously validated provider embeddings on their exact
source fingerprint. The 39-file snapshot verified after both ranked
and no-answer replays.

The approved 65-key map moved 494 registry rows, 5,019 vectors and
5,777 keyword rows. A second dry run found zero remaining changes.
The registry, keyword index and enabled vector collections went from
216 to 154 distinct spellings as predicted. Disabled document vectors
were excluded. Searches filtered by former `agent-bridge-II` and
`tailagent` returned the same card ordering as `TailAgent`. Stored-vector
anchors verified that all three original spellings remained searchable
through the former variant. Both vector inventories found zero missing,
and the ranked replay recorded no failed legs.

| Measure | Repaired reference | M4b revision 2 |
|---|---:|---:|
| On-topic share returned / fixed top five | 0.812 / 0.781 | 0.812 / 0.781 |
| Identifier recall@6 | 28/28 | 28/28 |
| Fact/runbook in top 3 | 0/26 | 0/26 |
| Gold MRR@6, recall@3, recall@6 | 0.960 / 0.867 / 0.967 | 0.960 / 0.867 / 0.967 |
| Graded nDCG@6 (unrounded) | 0.885188 | 0.884628 |
| Trimmed / returned slots (original 70) | 6 / 400 | 6 / 400 |
| No-answer probes empty and low | 20/20 | 20/20 |
| Cached search time p50/p90 (s, original 70) | 0.361 / 0.734 | 0.353 / 0.637 |

Of the original 70, only fixture 16 changed. For the fill-map restart
query, two cards previously filed under aliases entered at ranks 3
and 6. The grade-1 card at rank 3 moved to rank 4. The new rank-3
card, `memory_mem_183592ed09067dbf9bf81cb2`, identifies the process
host and `parker` tmux session. The fractional nDCG decrease requires
a planner judgment of that card. Two additional ungraded probes
gained results after their aliases merged. No ranking adjustment or
live migration was made.

Commands are the M4b sequence above with a repaired corpus as its input,
`m4b-rev2-inventory.py` for the inventory and
`emb-cache-hotfix.json` for the 78-query replay. The audit directory
contains `m4b-rev2-alias-counts.md`, `m4b-rev2-ranking-diff.json`,
and dry-run, apply, post-apply and vector-inventory results.

The planner judged both newly visible fixture-16 cards grade 1. With
those judgments applied to both frozen outputs, graded nDCG@6 is
0.882946 before migration and 0.888879 after. Grade-2 MRR and recall
remain identical. The alias migration was approved on that basis.

### M4b deployed (2026-12-03)

Live `master` fast-forwarded to `d399b3b`. Rollback tag
`pre-search-quality-m4b` points to `09944d8`. The API reached readiness
59 seconds after the migration window began. MCP stayed running.
The watcher and both timers were paused and restored.

The Chroma copy and SQLite backup API copies of the keyword index
and registry are under
`~/.local/share/knowledgeforge/backups/20261203-pre-alias-migration/`.
The SHA-256 manifest verified and both SQLite integrity checks passed.
Dry run and apply counted 494 registry rows, 5,019 vectors and
5,784 keyword rows. A repeat dry run and reconcile inspection returned
zero throughout. Vector inventory was clean both before and after.

All 223 live project-filter probes (rows 1591–1813) completed without
vector errors or fallback. All five former spellings returned the
same ordered refs as their canonical names, with similarities.
The project inventory showed 154 spellings and no residual approved
alias spellings. An MCP test discovery submitted under `tailagent`
was stored under `TailAgent`, found by its unique token, then rejected
and absent from both stores. Health and parity remained OK.

The verifier correlates numbered query probes to their collections
because the log redacts some workspace strings. Exclude preflight
rows 1089–1590 and deployment probes 1591–1824 from the real-agent
watch. The journals for the new service window were clean. Backup
and verification details are in the private `m4b-live-deploy.log`.

## M5c–g — watcher, warm health and embedding resilience

On the frozen corpus, reset, reconcile, normalize, cached vector
repair and the approved alias migration produced the M4b reference.
All 78 ranked lists matched M4b, including all 70 original queries.
All 20 no-answer probes remained empty and low confidence. The
39-file snapshot verified after the replay.

| Measure | M4b | M5c–g |
|---|---:|---:|
| On-topic share returned / fixed top five | 0.812 / 0.781 | 0.812 / 0.781 |
| Identifier recall@6 | 28/28 | 28/28 |
| Fact/runbook in top 3 | 0/26 | 0/26 |
| Gold MRR@6, recall@3, recall@6 | 0.960 / 0.867 / 0.967 | 0.960 / 0.867 / 0.967 |
| Graded nDCG@6 | 0.888879 | 0.888879 |
| Trimmed / returned slots (original 70) | 6 / 400 | 6 / 400 |
| Search seconds p50/p90 (original 70) | 0.353 / 0.637 | 0.338 / 0.647 |

On the repaired and aliased corpus, restarting a scratch API without
warm-up gave a first search of 2.196 s (2.153 s engine time). With
warm-up it fell to 1.421 s (0.943 s engine time). Readiness moved from
2.346 s to 18.352 s because startup runs the vector checks. Both
cases used the same cached query embedding. The earlier live cold
search took 14.4 s. The latest cached health latency while 12
searches ran was 66 ms median and 615 ms maximum. The earlier parity
request path reached 1,957 ms on the same concurrency pattern.
Post-deploy first-search latency remains to be measured on live.

On a separate fresh, cutoff-pruned unrepaired corpus, health reported
the exact ten broken memory-card filters and no other failing
collections. On a temporary API with a missing facts keyword row,
health reported degraded, the watchdog logged one degraded line
across three checks, and the external checker reported a facts
parity failure. Restoring the keyword row returned health and the
external check to OK, and the watchdog logged one recovery line.

The 24-hour live watcher baseline had 331 dashboard ingests among 408
indexed-file journal lines (81.1%). The path-rule test confirms
`bsbuilds/app.py` is eligible, and `.cache/x.json` and
`node_modules/x.js` are ignored. The 24-hour post-deploy check is
pending.

Embedding fault tests cover a recovered transport error, a recovered
HTTP 503, and a repeated failure returning a low-confidence keyword
envelope with a note. Conversation search preserves its source and
date filters when using the keyword path. Query stats count each
keyword-only response once. The full suite passed 131 tests with four
existing TestClient warnings. A final targeted run passed 20 tests.

For replay, use the standard guarded reset, reconcile and normalize
commands, run `m4b-repair-trial.py apply` with the validated cached
vectors, and apply aliases with the private `m4b-corpus.yaml`.
Run `run_eval.py` and `floor_eval.py` with `emb-cache-hotfix.json`.
Then run `m5f-health-latency.py` and `m5f-scratch-watchdog.py` from the
audit directory with the worktree on `PYTHONPATH`. Evidence files
include `m5cg-ranked.json`, `m5cg-health-latency.stdout`,
`m5f-degraded-detector.json` and `m5f-scratch-watchdog.log`.

The external `server-health/health-check.sh` patch is prepared as
`m5f-server-health.patch` in the audit directory. Its deployment
requires a dated copy of the original. The existing firewall check
is unchanged because the noninteractive iptables listing required a
password. No live changes were made.

### M5c–g startup and refresh revision

Scratch listened in 2.35 s and reported `warming`. A search sent then
returned six results in 2.01 s. Health reached `ok` in 17.69 s, and
the next search returned in 1.14 s. Cached health under 12 searches
had a 46 ms median and 685 ms maximum. Warm-up no longer delays
listener startup.

The warm full-filter pass took 17.35 s. The parity sample took
about 97 ms and an isolated keyword count took 123 ms. With parity
every 60 s and vectors hourly, the estimated sampler wall-time duty is
0.64%. Both cadences are configurable. Re-measure the full-filter
pass after the code index rebuild. A warming response stays healthy
for up to ten minutes, with no watchdog journal message.

### M5c–g live deployment

Deployed at `beb1d63` with rollback tag `pre-search-quality-m5cg`.
The suite passed all 133 tests. All 78 ranked lists matched M4b.
The live API listened after 3.27 s, first reported `warming`, and
reported `ok` after 21.50 s. The first search answered in 3.12 s,
compared with the previous 14.4 s. The search after `ok` took 1.52 s.
Both returned six results. Under 12 concurrent searches, cached health
took 31.8 ms median and 274.2 ms maximum.

All seven collection parity checks passed. Six populated vector
collections passed with zero failing filters. Project overviews were
empty. The manually triggered watchdog exited 0 with no health journal
message. The new processes logged no errors in the deployment checks.
Outgoing MCP PID 3052106 logged eight incomplete ASGI responses while
shutting down at 18:32:44 CET.

REST probe rows 1833–1846 had zero empty responses and zero leg errors.
Engine latency was 3,667.7/3,773.5 ms p50/p90 and embedding latency was
1,009.1/1,270.7 ms under the probe load. Exclude these rows from the
real-agent watch.

#### Ingest queue and search telemetry

The persisted queue contains 28 projects, all `done`. Its latest
completion was WellnessReachAI at 2026-06-02 13:30:35 UTC. The seven
scheduled runs from 17:15 through 18:45 CET on December 3 exited
successfully with `idle` and “No pending projects remain in the
ingestion queue.” Only running, retry and pending projects are eligible.
A scheduled tick does not revisit completed projects. New project
names enter as pending, but a rebuild must also reset the retained
projects and their saved cursors.

The displayed June timestamp is the persisted queue completion.
Successful ingests that create chunks through REST can advance it in
memory until the next API restart. The watcher independently recorded
44 non-dashboard file events with nonzero chunks in the preceding
24 hours, including five chunks for
`bshomebot/tests/test_doorman_adapters.py` at 01:28:16 CET.
The queue timestamp cannot establish the freshness of the whole code
index. No queue state was changed in this deployment.

The 18:35:19 CET health snapshot reported 30 rows with errors among
1,478 searches. These match 29 pre-repair vector fallbacks and one
transport error. Row 381 is from the planner's every-filter probe.
Rows 477–480 and 482–484 are pre-repair checks. The remaining fallback
rows are within 509–668, during retry verification before applying the
repair. Row 839 is the planner's aborted probe after a provider
disconnect at 18:01:01 CET. After it aged out, the 19:01:19 CET
health snapshot showed zero error rows among 1,010 searches.

#### Watcher observation

The first 15 minutes, from 18:32:57.411 to 18:47:57.411 CET, had
zero dashboard ingests and zero indexed-file events. No natural
source change appeared in the journal, so the positive live check
remains open. The scratch path tests passed. The 24-hour volume check
and the seven-day zero-vector-error window remain open.

## M5b/5d code rebuild trial

The tracked-file scanner and approved project list found 5,293 files
and 23,206 chunks. The parser reported no exceptions. A dry scan of
all configured roots took 5.74 s, and reading and hashing 83.8 MB of
eligible source took another 3.13 s on this host. An unchanged daily
pass requires that local work and the existing keyword hash lookup,
with no embedding calls or index writes.

OpenRouter listed the configured `openai/text-embedding-3-small` at
$0.02 per million input tokens. The input estimate was 3.70 million
tokens at four UTF-8 bytes per token, about $0.074, with a conservative
14.82 million token ceiling for the initial estimate. The approved trial
uses the application's credential loader and saves 1,536-dimensional
embeddings in a private SQLite cache keyed by provider, model and the
SHA-256 of exact chunk text. It accounts for every attempted batch
against a conservative $0.50 ceiling.

A scratch Chroma 1.4.1 copy accepted drop-and-recreate of `codebase`
and assigned a new collection UUID. The other inspected vector counts
stayed the same. The frozen corpus then passed the offline vector
inventory with code at zero. With the scratch API back up, a
memory-card search returned results, and a discovery create and reject
round trip succeeded while code was empty.

The rebuild and daily sweeps use the same REST queue action. It
compares eligible project paths and indexed content hashes. Each call
handles at most eight changed or removed files, at most two per project
visit, and stops starting file operations after a ten-second budget.
A single in-flight file operation may finish after that budget. An
embedding or write failure leaves the old version in place and the
project eligible for retry. The REST queue stores its sweep state
separately from the superseded ordinal queue, which remains available
through its legacy direct path. The watcher skips untracked Git files
and uses the same file replacement code. The watcher can still miss a
deletion or an event while stopped, which the daily sweep catches.

### Live plan for review

1. Tag the deployed revision at `pre-search-quality-m5bd`. Confirm free
   space and preflight the runner and search latency probe.
   Pause the ingest timer and watcher during the rebuild, and pause the
   watchdog during the offline window. Stop the API and confirm no
   process holds the stores.
2. In the offline window, back up Chroma, the keyword SQLite database
   and the code sweep state. Use a file copy and SHA-256 manifest for
   Chroma and the SQLite backup API with an integrity check for the
   keyword database. Export the old code collection's IDs,
   documents, metadata and embeddings and its keyword rows into the
   backup directory. Capture vector counts and the ID-level inventory
   for the six other enabled collections. Do not access the disabled
   documents vector collection.
3. Recreate the code collection with `index reset-code --apply`, clear
   code keyword rows and reset the code sweep state. Repeat the six
   other collections' vector counts and ID-level inventory before
   starting the API. If reset errors or any check differs, restore the
   full backup and reset to the tag before reopening note writes.
4. Start the API and restore the watchdog. Confirm note search and writes
   work. Drive the REST queue in bounded batches with at least 250 ms
   between batches. Sample note search while the rebuild runs and
   lengthen the pause if recent median note search exceeds 3 s.
5. After reopening note writes, a failed batch stops the loop and leaves
   the API serving notes and available code. Recover by fixing the cause
   and resuming the same sweep. Any code-only restoration from the export
   requires planner GO. Full-store restoration at this stage would lose
   newly written notes.
6. Verify code project names, size, parity, vector inventory, project
   filters, sentinel probes and warmed health. Re-enable the ingest timer
   and watcher after validation. The verification and rollout remain
   subject to planner review.

### Tracked sources skipped for unsupported extensions

These are present Git-tracked source, frontend and build files after
ignore rules. The count excludes documentation, data, assets and
files without an identifiable source extension. WellnessReachAI also has its existing `skip_code` override.
Fill-map-hub uses the filesystem scanner and has no Git-tracked count.

| Project | Unsupported extension counts |
|---|---|
| AndroidSynchApp | `.bat` 1, `.gradle` 3, `.html` 1, `.kt` 145, `.pro` 1, `.ps1` 4 |
| BShotline | `.css` 1, `.html` 1 |
| Bshome | `.cjs` 3, `.css` 1, `.html` 1 |
| MiniNavimoe | `.css` 1, `.html` 1 |
| Navimoe | `.css` 1, `.html` 1 |
| Remote-Sync | `.bat` 1, `.html` 1 |
| SentryOG | `.bat` 8, `.cjs` 6, `.cs` 19, `.csproj` 4, `.css` 2, `.html` 3, `.proto` 1, `.ps1` 8 |
| bouncycollection | `.css` 2, `.html` 1 |
| bs_alert_bot | `.css` 2, `.html` 2, `.ps1` 5 |
| bsdeals | `.css` 1, `.html` 1 |
| bsemulatorcontroler | `.css` 1, `.html` 2, `.ps1` 1 |
| bsgangmoves | `.css` 1, `.mjs` 2 |
| bsgangranking | `.css` 1, `.html` 1 |
| bshomebot | `.css` 1, `.html` 1 |
| bskillcount | `.css` 1, `.html` 1 |
| bslauncher | `.bat` 1, `.cmd` 1, `.html` 1, `.kt` 89, `.kts` 3, `.mjs` 18 |
| bslogs | `.css` 1, `.html` 1 |
| bsnavimoe-react | `.css` 1, `.html` 1 |
| bsplaybook | `.css` 1, `.html` 1 |
| bsringall | 0 |
| bssentrylistenner | 0 |
| bstimer | 0 |
| bsviewer | `.css` 2, `.html` 1 |
| supabase-admin | `.css` 1, `.html` 2, `.mjs` 1 |
| supabase-schema-viz | `.css` 1, `.html` 1 |
| WellnessReachAI | `.css` 2, `.mjs` 2, `.prisma` 1 |
| fill-map | `.bat` 2, `.cjs` 8, `.css` 7, `.html` 13, `.mjs` 1, `.ps1` 1 |
| battlesim | `.cmd` 1, `.html` 6 |
| battleintel | `.html` 1 |
| bsbuilds | `.css` 1, `.html` 1 |
| bslink | `.css` 2, `.html` 2, `.java` 1, `.mjs` 2, `.ps1` 8 |
| bsgazette | `.css` 1, `.html` 1, `.mako` 1, `.mjs` 1 |
| bsclaim | `.cc` 1, `.cmake` 1, `.dart` 29, `.iss` 1, `.kt` 1, `.kts` 3, `.ps1` 1 |
| thevault | `.css` 4, `.html` 27 |
| remote-play | `.css` 1, `.html` 3, `.mod` 1, `.ps1` 15, `.vbs` 1 |
| TailAgent | `.cs` 1,399, `.csproj` 46, `.css` 1, `.html` 1, `.mjs` 2, `.props` 2, `.ps1` 9, `.slnx` 1, `.targets` 1 |

Adding a tree-sitter language requires installing its grammar,
enabling its extension in configuration, mapping the extension and
grammar module in the parser, and testing the grammar's symbol
extraction. The next daily sweep would pick up newly supported
tracked files automatically.

### Method extraction follow-up

The first rebuild indexed 23,206 vectors in 147,588,428 bytes, or
6,360 bytes per vector, with no missing vectors or stale indexed
file hashes. Three of the four symbol probes passed. The fourth,
`_job_store_off_loop`, exposed a parser defect. `placer.py` was
tracked and held 11 chunks, yet none included the method. Tree-sitter
places 538 direct method definitions under the `Placer` body block;
the parser inspected the class node's immediate children.

JavaScript and TypeScript had the same wrapper issue for class methods,
as in `Bshome/client/src/App.jsx` and
`bsplaybook/frontend/src/lib/api.ts`. Go parsed receiver methods at
the module level, but the name lookup missed their `field_identifier`
nodes, including `governorLoop` methods in remote-play's
`agent/cmd/agent/wiring.go`. Rust method declarations are in an
`impl` declaration list. The Rust grammar fixture exercises that path;
the configured source scan found no Rust method example.

The parser now traverses class and impl bodies, unwraps decorated Python
methods, and preserves class or receiver context in the text and
qualified symbol metadata. It retains existing class summaries and the
400/80 token window for long methods, accounting for the context prefix
and preserving source line references. No new grammar was installed.

The revised dry scan found 39,055 chunks from the same 5,293 files.
It estimated 15,801 uncached texts and 11.59 MB of uncached input,
about $0.058 at four bytes per token or $0.232 by the conservative
byte ceiling. The original cached vectors are reused by exact text hash.
The `--rebuilt-code` evaluation flag admits current code timestamps and
still enforces the frozen date cutoff and excluded IDs for notes.
The replay keeps the existing search weights, floors and collection
handling.

The second scratch reset verified all six other collections against
their exact pre-reset inventory. A code-only export of 23,206 records
took 29.0 s and included the same number of keyword rows. This rehearsed
the export step for the smaller live rollback set of about 8,052 records.

### Method-complete corpus results

The second API sweep handled 5,293 files in 662 batches over 20m 23s.
The 250 ms pause stayed in place. During the sweep, cached-embedding
note searches took 0.438 s median and 1.374 s maximum, and a discovery
create and reject round trip succeeded. The longest queue call was
21.2 s, since its ten-second budget is checked between file operations.
The next queue call reported idle. The full suite passed 143 tests
with four existing TestClient deprecation warnings.

| Code index | Vectors | Vector directory bytes | Bytes per vector |
|---|---:|---:|---:|
| Live baseline | 8,052 | 349,739,428 | 43,435 |
| Method-complete corpus | 39,055 | 250,839,212 | 6,423 |

The size ceiling for 39,055 vectors is 387,425,600 bytes. Every
enabled collection had zero missing vectors and zero keyword/vector
reconciliation discrepancies. All 36 code project filters passed,
and no indexed code path was outside the selected source set or had
a stale content hash. The code names are AndroidSynchApp, BShotline,
Bshome, MiniNavimoe, Navimoe, Remote-Sync, SentryOG, TailAgent,
battleintel, battlesim, bouncycollection, bs_alert_bot, bsbuilds,
bsclaim, bsdeals, bsemulatorcontroler, bsgangmoves, bsgangranking,
bsgazette, bshomebot, bskillcount, bslauncher, bslink, bslogs,
bsnavimoe-react, bsplaybook, bsringall, bssentrylistenner, bstimer,
bsviewer, fill-map, fill-map-hub, remote-play, supabase-admin,
supabase-schema-viz and thevault.

| Symbol | Expected file | Code rank | Default rank |
|---|---|---:|---:|
| `_job_store_off_loop` | `placer.py` | 2 | 2 |
| `compute_allocation` | `fillmap_allocator.py` | 3 | 4 |
| `newWebRTCAPI` | `agent/cmd/agent/wiring.go` | 1 | 1 |
| `OpenRouterHostPanel` | `web/tailagent-console/src/components/OpenRouterHostPanel.tsx` | 1 | 1 |
| `PostgresEditorStore.load_frozen_input` | `backend/src/gazette/runtime_editor.py` | 1 | 1 |
| `governorLoop.applyFlags` | `agent/cmd/agent/wiring.go` | 1 | 1 |

The `placer.py` result pointed to lines 14965–14978. Scratch listened
in 2.23 s and reached health `ok` in 12.16 s. Cached-embedding search
during warm-up took 1.93 s and after warm-up took 0.97 s. Under 12
searches, health latency was 71 ms median and 441 ms maximum. Warm
vector self-test took 9.24 s on this run and the parity sample took
154 ms. At hourly and one-minute cadences, respectively, measured
sampler duty was 0.51%.

The provider cache recorded 25,726,338 attempted UTF-8 bytes across
both passes, including a transport retry. The conservative ceiling
at current pricing was $0.515 in total. The code-build API obtained
its vectors from the exact-hash cache. Allow about 20–25 minutes for
the live rebuild with cache hits, plus a short initial offline window
for backup, export, reset and verification. The live downtime budget
is three minutes and needs timing in preflight before committing to
the reset.

### Ranking gates

| Measure | M4b reference | Method-complete rebuild |
|---|---:|---:|
| Returned / fixed on-topic share | 0.812 / 0.781 | 0.829 / 0.829 |
| Identifier recall@6, all 78 queries | 29/29 | 28/29 |
| Fact or runbook in top 3 | 0/26 | 0/26 |
| Gold MRR@6 | 0.960 | 0.940 |
| Gold recall@3 | 0.867 | 0.773 |
| Gold recall@6 | 0.967 | 0.940 |
| Graded nDCG@6 | 0.888879 | 0.797957 |
| Empty, low-confidence negatives | 20/20 | 17/20 |

Only fixture 27 changed its best grade-2 rank. The fill-map plan
implementation discovery `discovery_c81cac94-c76f-4715-b00f-0ef75c015341`
moved from rank 1 to 2, displaced by the `fillmap_bx.py` module
summary from `codebase`, project `fill-map`. The `stuck_reports` identifier in fixture 6 fell out of the top six.
The three negative queries with results were “Unity shader graph
dissolve effect” (one code chunk), “income tax deduction home office
rules” (one memory card), and “stripe webhook signature verification”
(two code chunks). All 20 returned low confidence.

| Collection | Top 3 before | Top 3 after | Top 6 before | Top 6 after |
|---|---:|---:|---:|---:|
| Code | 5 | 50 | 14 | 118 |
| Discoveries | 152 | 117 | 274 | 204 |
| Memory cards | 49 | 39 | 111 | 82 |
| Facts | 0 | 0 | 1 | 0 |

The top-slot counts cover the original 70 queries. Across all
78 fixture queries, 63 ranked lists changed. The audit directory's
`m5bd2-ranking-diff.json` lists each changed query with both ordered
result ID lists. Its `m5bd2-gold-review.json` records the moved note,
displacer and collection mix. The ranking gates failed, so live
rollout remains held for planner judgment.

## D4 result

The keyword-only documents trial reused the method-complete corpus,
including 12,450 existing document keyword rows. The runner excluded
documents from its vector catalog and guarded vector collection access
for the entire ranked and negative replay. The 39-file snapshot
verified after both runs.

Enabling documents changed 10 of 78 ranked lists. Gold recall@6 fell
from 0.940 to 0.920 and nDCG@6 from 0.797957 to 0.791260. MRR and
recall@3 stayed at 0.940 and 0.773, and 17 of 20 negatives stayed
empty with all 20 low-confidence. Returned and fixed on-topic share
rose from 0.829 to 0.838. The no-regression gate failed, so documents
remain disabled. The audit directory's `m5bd2-d4-ranking-diff.json`
contains the changed results.

## M5b/5d rev 2

The scanner, watcher, single-file intake and reconciliation use the
same test exclusion patterns. Projects can replace the default list
via `project_ingest_overrides.<project>.code_test_patterns`. The
default search reserves slots for notes after the relevance floor,
keeps fused order and can fill unused slots with code. Explicit
collections bypass the rule. The replay used the production
`search_knowledge` default collection scope and selection behavior.

Reconciliation removed 1,232 indexed files and 18,449 chunks from
both indexes, and wrote zero replacement chunks. The eligible scan
contains 3,997 files, of which 2,883 produced indexed chunks. There
are 20,606 chunks and 17,524,575 UTF-8 bytes of chunk text. A repeat
queue call reported idle. Fresh inventory and keyword comparison
reported zero missing vectors and zero discrepancies.

| Project | Indexed files removed | Chunks removed |
|---|---:|---:|
| BShotline | 4 | 47 |
| Bshome | 28 | 68 |
| MiniNavimoe | 1 | 2 |
| Remote-Sync | 7 | 15 |
| SentryOG | 169 | 2,517 |
| TailAgent | 47 | 55 |
| battleintel | 3 | 22 |
| battlesim | 23 | 387 |
| bs_alert_bot | 13 | 157 |
| bsbuilds | 5 | 38 |
| bsclaim | 22 | 204 |
| bsdeals | 8 | 8 |
| bsemulatorcontroler | 7 | 105 |
| bsgazette | 26 | 217 |
| bshomebot | 18 | 154 |
| bskillcount | 7 | 378 |
| bslauncher | 3 | 4 |
| bslink | 14 | 44 |
| bslogs | 1 | 2 |
| bsringall | 1 | 24 |
| bssentrylistenner | 7 | 80 |
| bstimer | 2 | 26 |
| fill-map | 627 | 13,002 |
| fill-map-hub | 30 | 30 |
| remote-play | 150 | 812 |
| supabase-admin | 9 | 51 |

All other projects had zero indexed-file removals.

| Measure | M4b reference | Method-complete | Rev 2 |
|---|---:|---:|---:|
| Returned / fixed on-topic share | 0.812 / 0.781 | 0.829 / 0.829 | 0.854 / 0.838 |
| Identifier recall@6 | 29/29 | 28/29 | 29/29 |
| Fact or runbook in top 3 | 0/26 | 0/26 | 0/26 |
| Gold MRR@6 | 0.960 | 0.940 | 0.940 |
| Gold recall@3 | 0.867 | 0.773 | 0.793 |
| Gold recall@6 | 0.967 | 0.940 | 0.933 |
| Graded nDCG@6 | 0.888879 | 0.797957 | 0.813199 |
| Empty, low-confidence negatives | 20/20 | 17/20 | 17/20 |

Scores use the existing judgments. The 15 unjudged top-three results
for positive gold queries, 12 of them code, are in
`m5bd3-unjudged-gold.json` with their full text, rank and source.
No labels were added.

| Collection | Top 3 reference | Top 3 method | Top 3 rev 2 | Top 6 reference | Top 6 method | Top 6 rev 2 |
|---|---:|---:|---:|---:|---:|---:|
| Code | 5 | 50 | 35 | 14 | 118 | 69 |
| Discoveries | 152 | 117 | 130 | 274 | 204 | 238 |
| Memory cards | 49 | 39 | 41 | 111 | 82 | 92 |
| Facts | 0 | 0 | 0 | 1 | 0 | 1 |

All six symbol probes still returned the expected file. Code-only
and default ranks, respectively, were placer 1/1, allocator 1/2,
remote-play newWebRTCAPI 1/1, TailAgent 1/1, bsgazette method 1/1
and remote-play governorLoop method 1/1.

Fixture 6's account-scan screenshot discovery
`discovery_4b2f9ce2-cdee-4225-9321-9046ac3c9603` held the
`stuck_reports` note match. The method-complete run shifted it from
fused rank 2 to rank 8 and out of the result list. Code entered at
ranks 1, 3 and 4, led by `placer.py` and followed by
`test_placer_stuck_screen.py` and `test_promote_dispatch.py`.
The parser's `placer.py` hit also mentions `stuck_reports`; the
identifier measure tracks the frozen note match. In rev 2 the test
files are gone, and the original discovery returned at rank 6.

The same three negative probes still returned low-confidence hits.
“Unity shader graph dissolve effect” returned a battlesim
`battle_neutral.h` chunk matching `effect` and `graph`.
“income tax deduction home office rules” returned a quiet-systems
memory card matching `income` and `rules`.
“stripe webhook signature verification” returned two parts of
fill-map `Placer._prepare_fillmap_account_once`, both matching
`signature` and `verification`. The full returned texts and
matched terms are in `m5bd3-probe-diagnostics.json`.

A fresh code-only size proof used the exact 20,606 reconciled
IDs. The vector directory took 131,984,464 bytes or 6,405 bytes
per vector, below the 204,411,520-byte ceiling. The in-place
deletion trial retained 249,039,972 bytes because Chroma kept
the allocated segment. The ranking measurements used the
reconciled corpus. Both inventories found zero missing vectors.

The full warm vector self-test took 9.19 s and its parity sample
took 101 ms, for 0.423% sampler duty. All 36 code project filters
passed. Scratch started listening in 2.74 s, reached `ok` in
14.63 s and served searches in 1.96 s during warm-up and 0.72 s
afterward. Health under 12 searches took 60 ms median and 232 ms
maximum. The suite passed 146 tests with four existing warnings.
The live rebuild is held for review of the unjudged results.

### M5b/5d rev 3

The 15 planner judgments add two grade-2 results, twelve grade-1
results and one grade-0 result. Both orderings replayed all 78 queries
on the same corpus and verified the 39-file snapshot. A retains fused
order after the existing code cap. B moves selected code after the
selected notes, preserving order within each group. All 70 real
queries kept identical result membership.

| Metric | A, fused | B, notes first |
|---|---:|---:|
| Gold MRR@6 | 0.940 | 0.960 |
| Gold recall@3 | 0.800 | 0.833 |
| Gold recall@6 | 0.933 | 0.933 |
| Gold nDCG@6 | 0.858129 | 0.866581 |
| Note-only gold recall@3 | 0.793 | 0.860 |

The pre-rebuild note-only recall@3 was 0.867. Both orderings
retained all six default probes. A/B ranks were placer 1/2,
allocator 2/5, remote-play newWebRTCAPI 1/2, TailAgent 1/1,
bsgazette load_frozen_input 1/1 and remote-play applyFlags 1/1.

Three of 70 queries had a grade-2 or symbol-matching code result
move below rank three. The grade-2 code in fixtures 13 and 19
moved from rank 2 to 5. The exact `_job_store_off_loop` method
in fixture 29 moved from rank 1 to 5. Other qualifying results
within those same queries matched the class name only.

### M5b/5d deployment and cleanup

Live revision `0598a78` uses B. The initial offline window lasted
49.72 seconds. The six non-code inventories matched on both sides
of the reset. The backup at `backups/20261203-pre-code-rebuild/`
has Chroma, keyword SQLite, a manifest and an 8,092-vector code export.
The 499 API batches took 10m 32s. Note-search rolling median stayed
below 0.779 s. The scheduled queue contributed ten additional chunks.

The live index has 20,634 code vectors, 2,886 files and 36 projects.
The fresh code segment takes 131,926,504 bytes or 6,394 bytes per
vector. All 36 code filters and all six symbol probes passed. A
fill-map probe returned five notes followed by one code result at
row 1924. A final API restart interrupted listening for 4.38 s
and the startup self-tests and all parities passed. The outgoing
MCP process logged eight incomplete responses during its planned
restart. The final health sample reported zero search errors over
the preceding hour.

The code embedding cache missed 35 current Bshome chunks. At the
published model rate the estimated cost is $0.00025, with a
conservative $0.00102 bound for those input bytes. A natural source
change in Bshome's `client/src/App.jsx` was indexed at 20:52:45 CET,
just before the cutover. The first daily pass and 24-hour watcher
figures remain pending.

The old vector directory `77f6970b-a129-4bc9-a07c-148e21bfba5d`
had no segment row or open holder. Its backed-up contents matched
and passed the manifest check. Removing it reduced Chroma allocation
from 1,155,710,976 to 805,941,248 bytes. The other unreferenced
directory, `9cbee96d-42a5-4a06-89e6-b29a3f420d7a`, takes 335,872
bytes and remains present. Legacy `code`, `docs` and `openbrain`
each have zero records and no vector directory on disk.

The extra test and agent-tooling exclusions are expected to remove
485 chunks on the next reconciliation after deployment. The live
metadata estimate is 66 chunks in TailAgent, 142 in bs_alert_bot,
34 in bslauncher and 243 in fill-map. The battlesim analysis files
remain eligible.

## M5h C# and Kotlin corpus trial

**Review requested. Live deployment held.** The C# and Kotlin grammar
wheels were installed with verified hashes and no dependencies. The
core stayed at 0.25.2 and services were not restarted. All 151 tests
passed. The parser prefixes method chunks with the qualified owner and
includes the qualified method in metadata. Kotlin object methods use
their object's qualified name. Anonymous and named companion objects
use `Outer.Companion.method` and `Outer.<name>.method`, respectively.

The frozen trial added 11,581 chunks from 1,060 source files and removed
485 chunks from 51 newly excluded paths. After unrestricted
reconciliation hit an uncached Bshome edit, the remaining batches
seeded only the approved additions and removals and used the bounded
REST reconciliation to apply them. Two current Bshome hashes differ
from the frozen index. Provider spend was bounded by $0.6640 cumulative
and $0.1495 incremental, using input bytes as an upper bound on tokens.

| Measure | Post-rebuild B | M5h |
| --- | ---: | ---: |
| On-topic among returned | 0.84466 | 0.83810 |
| Identifier recall | 29/29 | 29/29 |
| Fact/runbook top 3 | 0/26 | 0/26 |
| Gold MRR | 0.960 | 0.960 |
| Gold recall@3 | 0.833 | 0.813 |
| Gold recall@6 | 0.933 | 0.933 |
| Gold nDCG | 0.866581 | 0.868321 |
| Note-only recall@3 | 0.860 | 0.840 |
| No-answer empty | 17/20 | 16/20 |
| No-answer low confidence | 20/20 | 19/20 |
| No-answer max results | 2 | 3 |

The previously quoted 0.854 on-topic reference was ordering A. The
comparison uses ordering B in both runs. Twenty-two of 78 ranked lists
changed. The grade-2 discovery on fixture 35 was displaced from the
top three by another discovery and stayed in the top six.
Across the 70 real queries, the top-three slots for discoveries, cards
and code changed from 151/53/2 to 152/53/1. Top-six slots for discoveries,
cards, code and facts changed from 238/92/69/1 to 239/93/72/1.

The SwiftUI probe returned one Kotlin navigation result at medium
confidence with no matched keyword terms. The Unity probe matched
`effect` and `graph`, the tax probe matched `income` and `rules`,
and the Stripe probe returned three results on `webhook` or
`signature` and `verification`. The ranking and floor stayed fixed.

All ten symbol probes passed. Each new probe ranked first in both modes,
with the method and its class context in the chunk. The six earlier
code-only/default ranks were 1/4, 1/5, 1/2, 1/1, 1/1 and 1/1.
All 36 code project filters passed. Parity was exact across seven
collections, with zero missing vectors and zero reconciliation drift.

The final corpus has 31,702 code vectors across 3,892 files and
24,421,629 UTF-8 bytes of indexed text. The reused scratch segment
occupies 318,548,940 bytes, or 10,048 bytes per vector, against the
314,483,840-byte size gate. It retains allocation from earlier
deletions. This run does not establish the size of an append to the
compact live segment. The warm vector self-test took 14.48 s and
parity took 589 ms, for 1.38% estimated sampler duty at the current
cadences. The scratch API listened in 2.36 s and reached ok in
16.55 s. Searches during and after warm-up took 2.32 s and 1.49 s.
Health under load was 71 ms median and 194 ms maximum.

Raw evidence, all four no-answer result texts with matched terms,
and the unjudged top-three results are in
`~/.local/share/knowledgeforge-search-eval-20261203/m5h-*.json`.

### M5h rev 2

**Live deployment held.** Default search retrieves separate keyword
candidate lists and fuses notes and code independently. Explicit
collection searches still fuse the requested collections together.
Default and explicit note searches returned identical note IDs in
identical order on all 78 fixture queries and all 20 no-answer probes.
A full note list uses all available slots. Reserving a code slot in
that case would violate the equality check.

With the M5h planner labels applied, including the newly positive
fixture 68, the archived pre-rebuild replay and rev 2 compare as
follows. The pre-rebuild column re-scores the saved note results.

| Note-only measure | Pre-rebuild | M5h rev 2 |
| --- | ---: | ---: |
| MRR@6 | 0.9615 | 0.9615 |
| Recall@3 | 0.8846 | 0.8333 |
| Recall@6 | 0.9679 | 0.9679 |
| nDCG@6 | 0.9071 | 0.9022 |

On the prior 25-positive cohort using the current labels and note-only
ranks, recall@3 is 0.8800 versus 0.8267. The earlier 0.867 reference
used the mixed result order. Fixture 35 still has its second answering
discovery at rank 4. Separate candidate budgets prevent competition
for retrieval slots. SQLite BM25 corpus statistics and the floor's
term frequencies still come from the shared keyword index.

All 50 grade-2 labels survived the floor. All ten symbols ranked first
in code-only mode and nine appeared in default mode. The fill-map
allocator probe filled all six default positions with eligible notes
and therefore had no code slot. Default ranks in probe order were
2, absent, 2, 1, 1, 1, 1, 2, 1 and 1.

Seventeen no-answer queries were empty. The mean was 0.15, the maximum
was one, and all 20 had low confidence. SwiftUI matched a Kotlin
navigation chunk just above the cosine floor without informative
term evidence. Unity returned a battlesim chunk on `effect` and
`graph`. Stripe returned a fill-map discovery on `webhook`.
Across the 78 fixture queries, confidence fell from high to medium
for fixtures 2, 3, 4, 10 and 63 and from medium to low for 21 and 42.

The code segment remains 318,548,940 bytes, 10,048 bytes per vector,
within the revised 393,104,800-byte ceiling. With five-minute parity
sampling and hourly vector checks, the prior scratch timings imply
0.60% sampler duty. Default replay latency was 0.606 s median and
1.034 s p90, versus 0.501 s and 0.785 s for rev 1 in the prior replay.
All 152 tests passed. No weights or floor share were changed. Evidence
is in `~/.local/share/knowledgeforge-search-eval-20261203/m5h-rev2-*`.

### M5h deployment gate

Default search now appends up to two independently ranked code results
after the requested note slots. Explicit collection limits are unchanged.
The 78-query and 20-probe checks preserved exact note ordering and the
rev 2 note-only scores. All ten symbols ranked first in code-only mode
and appeared in the formatted default response. The no-answer set had
17 empty probes, a mean of 0.15, a maximum of one, and all low confidence.
The MCP payload measured 12,075 characters at the median and 14,000 at
the maximum. The suite passed 153 tests.

The five high-to-medium changes from the first M5h replay kept the same
leading note, cosine and matched terms. The 470-document ceiling
reduced informative-term coverage and the high confidence rule stayed
the same. Query-level evidence is under
`~/.local/share/knowledgeforge-search-eval-20261203/m5h-final-*`.

## Final frozen-corpus comparison

The baseline is the locked, cutoff-pruned M0 revision 3. M5h uses the
same note cutoff and excludes the same 44 keys. It includes the rebuilt
code and the expanded 78-query suite. Gold labels evolved through planner
review, and fixture 68 raised the positive gold cohort from 25 to 26.
The original 70 queries remain the basis of the on-topic and singleton
checks. Latency uses cached query embeddings and was measured in separate
runs.

| Measure | M0 baseline | M5h final |
|---|---:|---:|
| On-topic@5, fixed slots | 40/105 (0.381) | 85/105 (0.810) |
| On-topic among returned top-five slots | 40/105 (0.381) | 85/103 (0.825) |
| Rare identifier recall@6 | 13/28 | 29/29 |
| Fact or runbook in unfiltered top three | 19/26 | 0/26 |
| Gold MRR@6 | 0.273 | 0.962 |
| Gold recall@3 | 0.267 | 0.808 |
| Gold recall@6 | 0.347 | 0.942 |
| Gold nDCG@6 | 0.342 | 0.876 |
| Note-only gold MRR@6 / recall@3 / recall@6 / nDCG@6 | Not measured separately | 0.962 / 0.833 / 0.968 / 0.902 |
| Original 70 queries returning fewer than six hits | 1 | 6 |
| Cached search time p50 / p90 | 0.554 / 1.028 s | 0.878 / 1.584 s |
| Cached embedding time p50 / p90 | 1.92 / 2.87 µs | 2.52 / 5.12 µs |
| Discovery keyword / vector rows | 1 / 561 | 560 / 560 |
| Code vectors | 8,026 after pruning | 31,702 |
| No-answer probes empty | 10/20 at the later pre-floor checkpoint | 17/20 |
| No-answer mean / maximum result count | 2.35 / 6 at the pre-floor checkpoint | 0.15 / 1 |
| No-answer confidence | 20/20 low at the pre-floor checkpoint | 20/20 low |
| Formatted response chars, median / max | Not measured | 12,075 / 14,000 |
| Default note ordering equal to explicit notes | Not measured | 98/98 |
| Grade-2 labels surviving the floor | No floor in baseline | 50/50 |
| Symbol probes, code-only top three / default present | Not measured | 10/10 / 10/10 |

The 560 final discoveries reflect the final frozen corpus after its
pruning and reconciliation. The original transcript full-page rate,
live journal error rate and live latency were recorded separately from
the frozen comparison. The outstanding live volume and error windows
are in [Open checks](search-quality-plan.md#open-checks).

The final scratch split-table trial moved the 31,702 code rows to a
separate FTS table. Note recall@3 rose from 0.8333 to 0.8654. Recall@6
fell from 0.9679 to 0.9487 and nDCG from 0.9022 to 0.9010, with MRR
unchanged at 0.9615. The migration criterion was not met.

Evidence is under the private audit directory
`~/.local/share/knowledgeforge-search-eval-20261203/` in
`rev3-1.json`, `rev3-2.json`, `m3-floor-before.json`,
`m5h-final-ranked.json`, `m5h-final-negative.json`,
`m5h-final-symbols.json` and `m5h-split-keyword-result.json`.
