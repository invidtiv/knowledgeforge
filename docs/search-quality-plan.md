# Search quality: implementation plan

Status: build and deployment accepted 2026-12-04. Three observation checks remain open.
Source: read-only audit of 122 real `search_knowledge` calls (70 unique queries) from agent transcripts, Sep 12 to Dec 3, 2026.

## Goal

An agent that searches KnowledgeForge gets the stored note that answers its question in the first results, can read it in full, and is told when nothing relevant exists. We can see every query and what was returned.

## Baseline of record (measured 2026-12-03)

| Measure | Baseline | How measured |
|---|---|---|
| On-topic share of top 5, unfiltered queries that name a system (n=21) | 0.381 | Project-match proxy, real engine |
| Rare identifier from the query found in top 6 (n=28) | 13/28 | Token exists in 1 to 8 entries in the cutoff corpus |
| Unfiltered queries with the lone runbook or fact in top 3 (n=26) | 19/26 | Real engine, cutoff corpus |
| Calls returning a full page regardless of relevance | 102/103 | Transcripts |
| Discoveries in keyword index / in vector store | 1 / 561 | SQLite counts |
| Code vector errors in the MCP server process | 58 of 81 searches | journald since Nov 8 |
| Cached eval search latency | 0.554 s p50, 1.028 s p90 | Mean of two fresh-corpus runs |
| Gold MRR@6, recall@3 and recall@6 | 0.273, 0.267, 0.347 | Grade 2, n=25 |
| Gold nDCG@6 | 0.342 | Grades 1 and 2, n=25 |
| Live search latency | 2.1 s median, 7.0 s p90 | journald |
| Query log with returned results | none | |

The prototype of Phases 2 and 3 scored 0.85 and 28/28 on the first two rows. Scripts: `/tmp/kf-audit` (throwaway, moved into the repo in Phase 0).

## Decisions taken

| Decision | Outcome |
|---|---|
| D1 | Commit the baseline on `search-quality` at `c16410f`. Preserve the snapshot and leave remote reconciliation to the owner. |
| D2 | MCP returns `{confidence, note, results}`. REST search snippets retain their list shape. |
| D3 | Index the approved project list and migrate approved aliases, with `TailAgent` canonical. |
| D4 | Keep documents disabled. The keyword-only trial reduced recall@6 from 0.940 to 0.920 and nDCG from 0.798 to 0.791. Keep the existing keyword rows. |
| D5 | Close the optional reranker without implementation. |
| Ingestion | Use the same hash-based reconciliation for the rebuild and daily sweeps. The watcher shares the file replacement path. |
| Tests | Exclude test paths and agent tooling in the scanner and watcher, with project overrides. |
| Default search | Rank notes and code independently. Return up to six notes by default, then append up to two code results. Preserve the explicit collection limit. |
| Languages | Add C# and Kotlin with method and owner context. Keep Dart and Kotlin scripts outside this rollout. |
| Health alerts | Send sustained health changes to the existing owner chat through `@invidtivmcpauthbot`. Warming is silent, unavailable needs two failed checks, and persistent alerts repeat at most every six hours. |

### Revised gates

- **On-topic denominator.** Use returned slots to measure precision when the floor leaves empty slots. Keep the original fixed-slot measure alongside it. Project matching is a proxy for relevance.
- **Alias count.** Count changed spellings across the registry, keyword index and enabled vector collections. Disabled documents are outside the vector migration and could retain legacy spellings.
- **Vector size.** Report bytes and bytes per vector against a ceiling of `2 × vectors × 6,200 bytes`. A reused segment retains allocation after deletions, so the former 1.6× bound was too close to fresh-segment sizing.
- **Note recall.** Rescoring the archived pre-rebuild note results with current labels gives recall@3 0.8846. The planner accepted 0.8333 with MRR and recall@6 unchanged. Separate candidate budgets prevent code from taking note slots, while shared FTS statistics can still change note ranks. A scratch split improved recall@3 but regressed recall@6 and nDCG, so the one-table design stays.

## Execution protocol

- D1 is complete at `c16410f` on `search-quality`. Develop and test in the worktree, use temporary data for tests, and commit one series per milestone. Leave origin reconciliation to the owner.
- D2 approves the MCP object response. REST keeps its list shape. D3 approves the project list and alias map. Existing aliases migrate under M4b after the frozen-corpus gates and a separate GO. The code rebuild follows the live single-owner cutover. D4 approves testing documents as keyword-only after Phase 3 and keeping them if no eval measure regresses. D5 closed Phase 6 without a reranker.
- Preserve the Phase 0 rollback backup and evaluate against a frozen corpus derived from it. Dry-run migrations on the eval corpus and take a fresh dated backup before each live migration. Exclude notes created on or after 2026-12-03 from eval scoring. Hand-label the 25-query gold set from the baseline, keyword-only, and vector-only pools before inspecting new ranking output.
- Report M0 through M4, M4b, M5a, M5b and M5c–M5g to the planner's T3 thread. Include commits, checklist, acceptance evidence, eval results, tests, live changes and open decisions. End the turn and wait for GO, FIX or HOLD before advancing. Report a blocked gate with evidence.
- Get the planner's explicit GO for live work. For an approved deployment, fast-forward local `master`, restart affected services, verify live behavior and report deployment evidence. Review the service changelog before service changes, and record operational changes in the machine AGENTS.md and changelog.
- Check Open Skills before each phase and record non-obvious findings in KnowledgeForge.

## Order and size

| Phase | What | Size | Depends on | Touches running services |
|---|---|---|---|---|
| 0 | Baseline, backups, eval harness | S | D1 | No |
| 1 | Query log | S | 0 | Restart |
| 2 | Keyword index parity | S | 0 | Restart, one-time backfill |
| 3 | Ranking | M | 2 | Restart |
| 4 | Result payload and tools | M | 3, D2 | Restart |
| 5 | Operations and index hygiene | M | 1, D3, D4 | Yes |
| 6 | Reranker (optional) | M | 4, D5 | Restart |

One commit series per phase on branch `search-quality`. Each phase ends with the eval run and a note of the numbers in this file.

---

## Phase 0: baseline and eval harness

Purpose: make every later change measurable against the real code, and make rollback possible.

To do
- [x] Create branch `search-quality` from `master`; commit the current working tree as the baseline (D1).
- [x] Back up `keyword_index.sqlite3`, `memory_registry.sqlite3` and the `chromadb/` directory to `~/.local/share/knowledgeforge/backups/20261203-pre-search-quality/`.
- [x] Move the audit scripts to `scripts/search_eval/` (`extract_transcripts.py`, `run_eval.py`).
- [x] Freeze the 70 real queries as `tests/fixtures/search_eval_queries.json` (query, project, source date).
- [x] `run_eval.py` calls the real code path (`engine.search`), not a reimplementation, and prints: on-topic@5, identifier recall@6, singleton pollution, results per query, latency.
- [x] Hand-label a gold set: for 25 queries, the ids of the notes that answer them. Add MRR and recall@6 on the gold set to `run_eval.py`.
- [x] Record baseline output in `docs/search-eval-results.md`.

Acceptance criteria
- `python scripts/search_eval/run_eval.py` on the baseline commit reproduces 0.381 (±0.03), 13/28 (±1) and 19/26 (±1) on the serialized, cutoff-pruned baseline; two fresh-copy runs must agree on aggregate quality metrics.
- Gold set has 25 labelled queries with grades 2 (answers the query) and 1 (useful on the same specific subject). Record grade-2 MRR and recall, graded nDCG@6, and the unjudged keys in each gold query’s top three.
- The eval resolves its data directory and refuses the live directory or any path outside the designated disposable corpus.
- The rollback snapshot matches its capture manifest of file paths, sizes, SHA-256 hashes and mtimes after the eval.
- Each milestone starts from a fresh copy of the snapshot, deletes post-cutoff entries from the disposable copy before retrieval, and records migrations applied to that copy.
- The eval only opens the disposable corpus. Live index sizes and mtimes may vary as live services continue writing.
- Backups exist and `sqlite3 <backup> "pragma integrity_check"` returns `ok` for both SQLite files.

---

## Phase 1: query log

Purpose: answer "what was searched and what was given" from data from now on.

Design
- New `src/knowledgeforge/core/query_log.py`, SQLite file `query_log.sqlite3` in `data_dir`, WAL, mode 0600.
- Table `search_events`: `id, ts, surface (mcp-http|mcp-stdio|rest|a2a|cli), tool, query, args_json, project, collections, n_candidates, n_returned, latency_ms, embed_ms, errors_json, results_json`.
- `results_json` per result: `rank, collection, chunk_id, project, title, score, cosine, bm25, kw_rank`.
- Table `context_fetches`: `ts, surface, ref, start_line, line_count`, so we can see whether agents open results.
- `errors_json` includes the failed embedding, keyword or vector leg, with the collection when applicable. `latency_ms` includes end-to-end search computation and `embed_ms` reports its embedding portion separately.

Written at the one choke point, [engine.py:420](../src/knowledgeforge/core/engine.py) `search()`, plus `search_conversations()` at line 3012, which does not go through `search()`.

To do
- [x] Implement `QueryLog` (append, prune, stats); a logging failure is caught and never fails a search.
- [x] Pass `surface` and `tool` from `mcp_server.py`, `rest_api.py` and `auth/a2a.py` into the engine call.
- [x] Log `get_knowledge_context` calls to `context_fetches`.
- [x] Config: `query_log_enabled: true`, `query_log_retention_days: 180`; prune from the existing 15-minute queue timer.
- [x] CLI: `knowledgeforge queries tail`, `queries stats --days N`, `queries export --since DATE` (JSONL).
- [x] REST: `GET /api/v1/queries?since=&limit=` on loopback only.
- [x] Tests: one row per search, results captured, logging failure does not break search, prune works.
- [x] Document in `docs/operations.md`.

Acceptance criteria
- One search through each of MCP HTTP (8743), MCP stdio and REST (8742) produces exactly one row each, with the correct `surface` and the full result list.
- With `query_log.sqlite3` made read-only, searches still succeed and one warning is logged.
- `knowledgeforge queries stats --days 7` prints: searches, zero-result rate, error count per collection, latency p50 and p90, share of searches followed by a context fetch.
- Rows older than the retention window are gone after a prune run.

---

## Phase 2: keyword index parity

Purpose: every stored note is findable by its exact words. Today discoveries, facts and runbooks are written to the vector store only.

Root cause
- [discovery/manager.py:118](../src/knowledgeforge/discovery/manager.py) `create()` and the update, confirm and reject paths never touch the keyword index.
- [engine.py:2513](../src/knowledgeforge/core/engine.py) `store_semantic_record()` has the same gap.
- [engine.py:126](../src/knowledgeforge/core/engine.py) `_bootstrap_keyword_index()` skips any collection whose keyword count is above zero, so one row hides 560 missing ones.
- `get_stats()` reports keyword counts only.

The `/api/v1/stats` response keeps existing keyword totals and adds `collection_parity`. Health reads counts from persisted Chroma metadata to avoid loading vector segments.

To do
- [x] Add `KeywordIndex.delete_by_ids(collection, ids)`.
- [x] Give `DiscoveryManager` the keyword index; sync on create, merge-update, update, confirm and reject.
- [x] Sync the keyword index in `store_semantic_record`, `update_semantic_record_status`, `replace_semantic_record` and discovery promotion.
- [x] Replace the bootstrap rule with reconciliation: compare id sets per collection, upsert missing rows, delete orphans.
- [x] CLI `knowledgeforge index reconcile [--dry-run] [--collection X]`. Run automatically at start-up for the small collections only (discoveries, facts, runbooks, project_overviews, memory_cards).
- [x] `get_stats()` returns vector count, keyword count and `parity` per collection; `/api/v1/health` reports `degraded` when any collection drifts by more than 1%.
- [x] One-time backfill on the live index (expected: 560 discoveries, 5 facts, 2 runbooks, about 190 conversation chunks).
- [x] Tests: store, update and reject a discovery and a semantic record; assert keyword search follows each step.

Acceptance criteria
- After the backfill, vector and keyword counts are equal for discoveries, facts, runbooks and memory_cards; `index reconcile --dry-run` reports zero changes.
- A new discovery containing a unique token is returned by a keyword-only query for that token immediately after `store_discovery` returns.
- A rejected discovery no longer appears in keyword results.
- `/api/v1/stats` shows both counts and `parity: ok` for every collection.
- Eval: identifier recall@6 does not drop below baseline (the gain arrives with Phase 3).

---

## Phase 3: ranking

Purpose: rank by evidence, not by position inside a collection.

Root cause, [engine.py:516 to 598](../src/knowledgeforge/core/engine.py)
- Concurrent per-collection keyword searches shared one SQLite connection, producing incorrect rows and intermittent SQLite errors. Phase 0 serialized connection access. Phase 3 replaces the per-collection lexical fan-out with one query.
- Keyword score is `1/(1+rank)` per collection, so the first keyword hit of every collection gets +0.30 however weak the match. A collection with one row always wins that bonus.
- Vector score is `1 - distance/2`, which maps unrelated text to about 0.65 and squeezes the useful range to about 0.035 after weighting.
- Trust multiplies the whole score (a discovery loses 15%, an unconfirmed one more), which outweighs the similarity signal.
- `min_score_threshold` 0.35 sits below the score of unrelated text, so it never filters.
- `_build_where_filter` sets `project = None` (line 687) and filters after retrieval, which starves large collections.

Design
- Vector leg: top N per collection (N = max(40, 5 × max_results)), similarity = `1 - distance`.
- Keyword leg: one FTS query across the selected collections (`collection IN (...)`), ordered by BM25, so scores are comparable across collections.
- Fusion: weighted reciprocal rank fusion over the two global rankings (`k = 60`), times a soft trust factor `0.85 + 0.15 × trust` so trust breaks ties.
- Returned per result: `score` (fused, normalised to 0 to 1), `similarity` (cosine), `matched_terms` (query terms present).
- Relevance floor replaces the dead threshold: below `search_min_cosine`, a result must match at least `search_rescue_min_idf_share` of the full query’s IDF mass through informative matches. Term rarity is computed from FTS document frequency and bounded by `search_rescue_max_df_fraction`. Tune the lexical fallback on even no-answer and even gold queries.
- Response-level `confidence: high | medium | low` from top cosine and term coverage.
- All weights and limits live in config.

To do
- [x] Extract fusion into a pure function `fuse(vector_hits, keyword_hits, params)` in a new `core/ranking.py`, with unit tests.
- [x] Add a global BM25 query to `KeywordIndex` (multi-collection, project filter in SQL).
- [x] Rewrite `engine.search()` to use the two legs and `fuse()`; keep the public signature and the `n_results` / `min_score` aliases.
- [x] Project filter push-down: add a lowercased `project_norm` metadata field at write time, dry-run and backfill the eval corpus by metadata update (no re-embedding), and filter in the vector query. Live migration requires GO.
- [x] Calibrate the cosine threshold on even gold queries and the lexical IDF fallback on even no-answer and even gold queries. Keep all original grade-2 notes and report both halves and sensitivity.
- [x] Collapse duplicates: at most 2 chunks per file, one result per identical normalised title, and one result per identical normalised content.
- [x] Unit tests built from recorded audit cases:
  - a one-row collection with a weak match does not reach the top 3;
  - "remote-play TURN coturn relay" ranks a remote-play TURN note first;
  - a query with no related notes returns `confidence: low` and fewer than `max_results` results.
- [x] Run the eval; record numbers in `docs/search-eval-results.md`.

Note: `_score_with_boost` ([engine.py:741](../src/knowledgeforge/core/engine.py)) is already unused. Leave it; removal is a separate clean-up.

Acceptance criteria (eval through the real code path)
- On-topic share of returned top-5 results at least 0.80, with the fixed-slot value reported beside it. The planner corrected this criterion after M3 rev 2 review because the relevance floor can intentionally leave slots empty, including when it removes same-project notes on a different subject.
- Identifier recall@6 at least 26/28 (baseline 13/28).
- Lone runbook or fact in top 3 for at most 2 of 26 unfiltered queries (baseline 19).
- Gold MRR and nDCG are at least M2’s and no gold query loses more than 2 ranks.
- On the 20 no-answer probes, mean result count is at most 1.0, no query returns more than 3, and every response reports low confidence. All original grade-2 notes must survive the floor. Gold MRR, recall@6 and nDCG must stay within 0.02 of the rejudged M3 revision 1 reference.
- A project-filtered code query returns code from that project when the project is indexed.
- Eval search time with cached embeddings at p50 and p90 is no worse than baseline +20%. Judge live latency from the query log after deployment, with embedding time reported separately.
- Existing tests pass; REST `/api/v1/search` response shape is unchanged apart from added fields.

---

## Phase 4: result payload and tools

Purpose: an agent can judge and read a result without a second call, and can make that second call when it needs to.

Root cause
- [models.py:138](../src/knowledgeforge/core/models.py) `SearchSnippet` carries only `text_preview, file_path, start_line, end_line, score`.
- Previews are cut at 700 characters ([engine.py:803](../src/knowledgeforge/core/engine.py)); 79% of discoveries and 48% of memory cards are longer.
- Discoveries return an empty `file_path`, so `get_knowledge_context` cannot fetch the rest.
- A project filter that matches nothing returns an empty list with no explanation.
- Project names are fragmented: 90 distinct values, with four spellings of one project.

To do
- [x] Extend `SearchSnippet` with `ref, collection, project, title, date, status, trust, similarity, matched_terms` (additive).
- [x] Stable refs: `memory://<id>` (exists), `discovery://<id>`, `semantic://<type>/<id>`, file path plus lines for code and documents.
- [x] Notes (memory cards, discoveries, facts, runbooks) return full text up to 2,000 characters; code, documents and conversations stay at 700 with path and lines.
- [x] Memory card text returns body and why only; project, type, title and status move to their fields.
- [x] `get_knowledge_context` accepts `discovery://` and `semantic://` refs and returns the full text.
- [x] MCP `search_knowledge` returns `{confidence, note, results}` (D2). When a project filter matches no stored notes, `note` says so and lists the three closest known project names.
- [x] Project aliases: `project_aliases` in config, applied in `_canonical_project_name` on write and on query (implemented); one-time migration of registry, vector metadata and keyword rows for the approved list (D3).
- [x] Rewrite the `search_knowledge` docstring to state what is indexed, what each field means and when to pass `project`.
- [x] Remove the duplicated header block in `search_memory_cards` output ([mcp_server.py:247](../src/knowledgeforge/interfaces/mcp_server.py)).
- [x] Update `docs/api-reference.md` and the bootstrap prompt in `docs/`.
- [x] Contract tests for the snippet fields, the three ref types and the empty-project note.

Acceptance criteria
- A 1,500-character discovery is returned complete in one `search_knowledge` call.
- `get_knowledge_context("discovery://<id>", 1)` returns the full discovery text; the same for `semantic://`.
- Every result has non-empty `ref`, `collection` and `title`, and a `project` whenever the stored note has one.
- A search with `project="bschat"` (no stored notes) returns `results: []` and a `note` naming the closest projects.
- After the alias migration, the approved variants resolve to one project name each, and a filtered search returns notes stored under every former variant.
- A default response is at most 14,000 characters, with up to six notes and two appended code results.
- Eval numbers are equal to or better than Phase 3.

---

## M4b: approved project aliases

- [x] Get owner approval for the spelling map. `TailAgent` is canonical for
  `agent-bridge-II` and `tailagent`.
- [x] Dry-run and apply the map on a reset, reconciled and normalized frozen
  corpus. Verify repeat migration reports no pending rows.
- [x] Verify a former spelling retrieves records originally stored under
  each spelling of that project. Verify the distinct project spelling
  count falls by the approved aliases that actually occur across the
  registry, keyword index and enabled vector collections. Disabled
  document vectors stay outside this check.
- [x] Verify the repaired corpus against M4. The planner accepted the changed list after grading the newly reachable fill-map notes.
- [x] After GO, take fresh backups of the registry, keyword index and
  vector store before applying the live migration.

## Phase 5: operations and index hygiene

Purpose: the index stays correct and current without attention.

Root cause
- Two processes own the same embedded vector store: the REST API (code ingest) and the MCP server (discoveries, memory cards). The MCP process reports "Error finding id" for code vectors on 58 of 81 searches; the REST process does not.
- The watcher re-ingests `Remote-Sync/.cache/remotesync/dashboard.json` about every 4 seconds: 7,479 of 8,404 ingests since Nov 8.
- [watcher_lightweight.py:100](../src/knowledgeforge/interfaces/watcher_lightweight.py) matches ignore patterns as substrings of the full path, so `build` also excludes `bsbuilds`.
- `project_paths` is stale: ScraptRunBot was deleted on 2026-10-31 and is 26% of the code index; fill-map (65 of 122 queries) and other active projects are absent.
- The code vector directory is 332 MB for 8,052 vectors, about seven times the expected size.
- Sessions started in this repo load `~/.config/knowledgeforge/config.yaml`, an older file that names a different embedding model.

To do

5a. Single owner
- [x] Restart `knowledgeforge-mcp.service` at cutover and confirm a code search returns vector hits.
- [x] Parity table: each of the 22 MCP tools against a REST route; add the missing routes (at least project context).
- [x] Add a thin REST client with the method names `mcp_server.py` uses. `get_engine()` defaults to the API at loopback and honors `KNOWLEDGEFORGE_API_URL`.
- [x] Prepare the tracked MCP service drop-in and `.mcp.json` with `KNOWLEDGEFORGE_API_URL=http://127.0.0.1:8742`. Keep the in-process engine behind explicit `KNOWLEDGEFORGE_MCP_BACKEND=engine`.
- [x] Install the MCP service drop-in and deploy `.mcp.json` after GO.
- [x] CLI commands that open the engine print a warning when the API is running; document "stop services first" for the maintenance scripts in `scripts/`.

5b. Rebuild the code index
- [x] Back up Chroma and the keyword index and export code records during a short offline window. Recreate an empty `codebase` collection and verify the non-code inventories before reopening the API.
- [x] Run bounded code reconciliation through the API. The live rebuild reused embeddings by provider, model and text hash. Test exclusion reduced the initial live build to 20,634 vectors.

5c–5g first item
- [x] Cache health parity on a five-minute cadence. Serve the cached value and keep parity counting off the health request path.

5c. Watcher
- [x] Match ignore patterns on path components, reusing the project scanner rules.
- [x] Add `.cache` to `ignore_patterns`.
- [x] Test: `bsbuilds/app.py` is watched, and `.cache/x.json` and `node_modules/x.js` are ignored.

5d. Coverage
- [x] Get owner approval for the project list. Add fill-map, fill-map-hub, remote-play at `/home/bsdev/BS/remote-play/app`, battlesim, battleintel, bsbuilds, bslink, bsgazette, bsclaim, thevault and `/home/bsdev/BS/agent-bridge-II` under `TailAgent`. Remove ScraptRunBot and bsvmadminbot. Leave bschat out.
- [x] Use tracked files from `git ls-files` for Git roots with the existing extension and ignore rules. Retain the filesystem scan for other roots. Dry-run chunk counts before embedding.
- [x] Implement the bounded project reconciliation used by the rebuild and daily sweeps. It checks hashes for new and changed files, removes out-of-scope paths and skips unchanged chunks. The watcher skips untracked Git code and shares the file replacement path.
- [x] Documents (D4): closed. The keyword-only corpus trial reduced gold recall@6 from 0.940 to 0.920 and nDCG from 0.798 to 0.791. Documents stay disabled and their keyword rows remain. The trial never opened the documents vector collection.

5e. One config
- [x] Point the worktree `.mcp.json` at the API and the repository `config.yaml`.
- [x] Archive `~/.config/knowledgeforge/config.yaml` with a dated suffix and link the old path to the repository config. `secrets.env` stays where it is.

5f. Health
- [x] `/api/v1/health` reports cached parity and vector self-tests by collection, including every stored project filter. It also reports the last successful ingest and the last hour of search errors.
- [x] Retry query embeddings once on transport errors and HTTP 5xx. Return a low-confidence keyword-only search with a note when vector search is unavailable, and count those responses in query statistics.
- [x] Prepare the watchdog post-check and the server-health check. Log degradation on state changes and at most hourly thereafter. Start an inactive API without restarting a running degraded API. Telegram health alerts followed in M5i.
- [x] Demonstrate one degraded journal line and one external fail line on scratch, then recovery.
- [x] Deploy the watchdog post-check and external server-health change after GO.

5g. Records
- [x] Add KnowledgeForge service rows to `/home/bsdev/AGENTS.md` and record M5a in `/home/bsdev/reports/agents-changelog.md`. Record later operational changes in the same files at their cutovers.

Acceptance criteria
- `lsof` shows `chroma.sqlite3` open in exactly one long-running process.
- Seven days of query log contain zero vector errors for any collection.
- Watcher ingests of `dashboard.json` in 24 hours: 0. Total single-file ingests per day drop by at least 80%.
- The code index contains no ScraptRunBot chunks and no project named `src`, `scripts`, `components` or similar path fragments.
- The code vector directory is at most 2 × (code vector count × 6.2 KB). Report vector count and bytes per vector before and after the rebuild.
- A search with `project="fill-map"` returns at least one code result for a query that names a fill-map source symbol.
- A session started in this repo and a session started elsewhere report the same embedding model and data directory.
- `/api/v1/health` returns `ok`; breaking parity on purpose turns it `degraded` and triggers one alert.
- Eval numbers are equal to or better than Phase 4.
- AGENTS.md and the changelog are updated in the same change-set.

---

## Phase 6: reranker

- [x] Close as deliberately skipped under D5. The final gold recall@3 is above the 0.80 intervention threshold.

## Out of scope

- Replacing the vector store or the embedding model. The right note typically scores about 0.7 cosine against 0.4 to 0.5 for the rest, so the embeddings separate well.
- Changing the conversations collection (24,253 chunks; no agent queried it in the audited period).
- The memory-card answer synthesis path.

## Rollback

Follow the [tag-by-tag operations instructions](operations.md#rollback-tags) and the maintenance window rules. Once note writes have resumed, recover code forward and preserve the live note stores.

## Definition of done

- Phases 0 to 5 accepted, with eval numbers recorded per phase in `docs/search-eval-results.md`.
- Seven consecutive days of query log with no vector errors and health `ok`.
- A summary of outcomes stored in KnowledgeForge.

### Post-rebuild milestones

- [x] M5h deployed at `93412be`, following the ranking correction at `85f538b`. Add vetted upstream C# and Kotlin parsers, exclude test paths, and reconcile through the live API.
- [x] M5i deployed at `4fe6e5a`. Confirm the gateway's bot, test alerts on scratch and send one live enablement message to the owner chat.

The reranker, Dart, split keyword table, and changes to the external health script's firewall check were deliberately left out.

## Open checks

### First scheduled daily reconciliation

First eligible after **2026-12-05 01:07:34 CET**, on the next timer tick.
Run after the sweep finishes. Sum the logged `handled`, `written`
and `removed` counts across its runs and note elapsed time. The
queue reports chunks written and files removed; it does not expose
separate added/changed file counts or a provider-call counter.

```bash
journalctl --user -u knowledgeforge-ingest-queue.service \
  --since '2026-12-05 00:07:34 UTC' --no-pager -o short-iso
curl -fsS http://127.0.0.1:8742/api/v1/queue/status | jq .
```

### 24-hour watcher volume

First runnable **2026-12-04 18:32:45 CET**. Pass if dashboard ingests
are zero and there are at most 81 indexed-file lines, an 80% reduction
against the 408-line baseline.

```bash
journalctl --user -u knowledgeforge-watcher.service \
  --since '2026-12-03 17:32:45 UTC' --until '2026-12-04 17:32:45 UTC' \
  --no-pager -o cat |
awk '/ INFO Indexed / || / INFO .*Indexed / {total++; if (/Remote-Sync\/\.cache\/remotesync\/dashboard\.json:/) dashboard++}
     END {printf "indexed=%d dashboard=%d baseline=408 reduction=%.1f%%\n", total, dashboard, 100*(408-total)/408}'
```

### Seven-day vector errors and health

The window restarted when the successful live repair reopened at
**2026-12-03 16:57:52.412406552 UTC**, recorded in
`m3-repair-retry-ready-since`. First runnable after
**2026-12-10 16:57:52.412406552 UTC**. Count every vector-leg error,
including recovered unfiltered fallbacks. Review journal coverage and
any degraded or unavailable samples, and confirm current health.
The watchdog is silent while healthy, so its journal is a record of
reported failures rather than a continuous health time series.

```bash
python3 - <<'PY_CHECK'
import sqlite3
from pathlib import Path

path = Path.home() / ".local/share/knowledgeforge/query_log.sqlite3"
start = "2026-12-03T16:57:52.412407+00:00"
end = "2026-12-10T16:57:52.412407+00:00"
with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
    print("searches:", db.execute(
        "SELECT count(*) FROM search_events WHERE ts >= ? AND ts < ?", (start, end)
    ).fetchone()[0])
    rows = db.execute("""
        SELECT s.id, s.ts, json_extract(e.value, '$.collection')
        FROM search_events s, json_each(s.errors_json) e
        WHERE s.ts >= ? AND s.ts < ? AND json_extract(e.value, '$.leg') = 'vector'
        ORDER BY s.id
    """, (start, end)).fetchall()
    print("vector leg errors:", len(rows), rows)
PY_CHECK
journalctl --user -u knowledgeforge-mcp-watchdog.service \
  --since '2026-12-03 16:57:52 UTC' --until '2026-12-10 16:57:53 UTC'   --no-pager -o short-iso
curl -fsS http://127.0.0.1:8742/api/v1/health |
  jq '{status, collection_parity, vector_self_test}'
```
