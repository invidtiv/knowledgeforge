# KnowledgeForge Operations Runbook

This runbook covers day-2 operations for a shared MCP deployment:

- One always-on KnowledgeForge MCP server process
- Multiple clients connecting through `mcp-remote`
- A watchdog timer that removes stale duplicate MCP processes

## Service Topology

Recommended user services:

- `knowledgeforge-api.service` -> REST API (`127.0.0.1:8742`)
- `knowledgeforge-watcher.service` -> live file sync watcher
- `knowledgeforge-mcp.service` -> shared MCP endpoint (`127.0.0.1:8743/mcp`)
- `knowledgeforge-mcp-watchdog.timer` -> runs watchdog every 2 minutes

## Enable and Start

```bash
systemctl --user daemon-reload
systemctl --user enable --now knowledgeforge-api.service
systemctl --user enable --now knowledgeforge-watcher.service
systemctl --user enable --now knowledgeforge-mcp.service
systemctl --user enable --now knowledgeforge-mcp-watchdog.timer
```

## Quick Health Check

```bash
systemctl --user is-active knowledgeforge-api.service
systemctl --user is-active knowledgeforge-watcher.service
systemctl --user is-active knowledgeforge-mcp.service
systemctl --user is-active knowledgeforge-mcp-watchdog.timer
```

Check listeners:

```bash
ss -lntp | rg -n ':8742|:8743'
```

Expected:

- `:8742` bound by KnowledgeForge REST API process
- `:8743` bound by KnowledgeForge MCP shared server process

## Verify Single MCP Process

```bash
ps -eo pid,ppid,etime,rss,cmd | rg 'knowledgeforge.interfaces.mcp_server'
```

Expected in shared mode:

- Exactly one heavy Python process managed by `knowledgeforge-mcp.service`
- Small per-client `mcp-remote` processes are normal

Memory summary:

```bash
ps -eo rss,cmd | awk '/knowledgeforge\\.interfaces\\.mcp_server/ {sum+=$1; n++} END {printf("count=%d total_rss_gb=%.2f\n", n, sum/1024/1024)}'
```

## Client Configuration Sanity

All MCP clients should use:

```json
{
  "command": "npx",
  "args": ["-y", "mcp-remote", "http://127.0.0.1:8743/mcp"]
}
```

If a client is still configured with:

```json
{
  "command": "/home/bsdev/knowledgeforge/.venv/bin/python",
  "args": ["-m", "knowledgeforge.interfaces.mcp_server"]
}
```

it will spawn a separate Python MCP process per client/session.

## Watchdog Operations

Run watchdog immediately:

```bash
systemctl --user start knowledgeforge-mcp-watchdog.service
```

Show timer schedule:

```bash
systemctl --user list-timers --all | rg knowledgeforge-mcp-watchdog
```

Watchdog logs:

```bash
journalctl --user -u knowledgeforge-mcp-watchdog.service -n 100 --no-pager
```

## Common Troubleshooting

### 1) Duplicate MCP Python processes appear

1. Run watchdog once:

```bash
systemctl --user start knowledgeforge-mcp-watchdog.service
```

2. Re-check process count:

```bash
ps -eo pid,cmd | rg 'knowledgeforge.interfaces.mcp_server'
```

3. If duplicates keep returning, one or more clients are still configured for direct stdio launch. Update them to `mcp-remote`.

### 2) Shared MCP endpoint unavailable

Check service status:

```bash
systemctl --user status knowledgeforge-mcp.service --no-pager -n 80
```

Restart service:

```bash
systemctl --user restart knowledgeforge-mcp.service
```

### 3) High memory or swap pressure

Check memory and swap:

```bash
free -h
```

Check top KnowledgeForge memory consumers:

```bash
ps -eo pid,rss,cmd | rg 'knowledgeforge|mcp-remote' | sort -k2 -nr | head -n 20
```

If needed, restart noisy components:

```bash
systemctl --user restart knowledgeforge-watcher.service
systemctl --user restart knowledgeforge-mcp.service
```

## Emergency Cleanup (Safe)

Keep the shared service PID, terminate stale direct MCP server processes:

```bash
MAIN_PID="$(systemctl --user show knowledgeforge-mcp.service -p MainPID --value)"
ps -eo pid,cmd | awk '/knowledgeforge\\.interfaces\\.mcp_server/ {print $1}' | awk -v main="$MAIN_PID" '$1!=main' | xargs -r kill
```

Then verify:

```bash
ps -eo pid,etime,rss,cmd | rg 'knowledgeforge.interfaces.mcp_server'
```

## Important Paths

- Shared MCP service unit: `~/.config/systemd/user/knowledgeforge-mcp.service`
- Watchdog service unit: `~/.config/systemd/user/knowledgeforge-mcp-watchdog.service`
- Watchdog timer unit: `~/.config/systemd/user/knowledgeforge-mcp-watchdog.timer`
- Watchdog script: `~/.local/bin/knowledgeforge-mcp-watchdog.sh`
- MCP server code: `src/knowledgeforge/interfaces/mcp_server.py`


## Search query log

KnowledgeForge writes one event per hybrid or conversation search to
`query_log.sqlite3` in the configured data directory. The database uses WAL
and is created with mode 0600. It records the query, filters, surface, tool,
candidate and result counts, and the ranked result IDs and score components.
`latency_ms` is elapsed engine time, including embedding. `embed_ms` is the
embedding portion. `errors_json` records the leg, affected collection when
applicable, and exception class. Existing service logs carry the diagnostic
messages. The log also records attempted context reads when a tool calls
`get_knowledge_context`. Recognizable credential patterns are redacted in
query and context text before storage.

```bash
knowledgeforge queries tail --limit 20
knowledgeforge queries stats --days 7
knowledgeforge queries export --since 2026-12-01 > search-events.jsonl
curl -fsS 'http://127.0.0.1:8742/api/v1/queries?since=2026-12-01&limit=100'
```

The HTTP query log is available on direct loopback requests to the REST
service. The authentication gateway marks proxied requests so they cannot
access this route. When deploying the query log for the first time, restart
the authentication gateway with the new proxy code before restarting the REST
service.

The existing 15-minute ingest run prunes search and context rows older than
`query_log_retention_days` (180 by default). Set `query_log_enabled: false`
to stop recording and automatic pruning. A logging failure emits a warning
and the search can still return results. A context follow-up matches a
returned reference on the same surface within 10 minutes and is attributed
to the most recent matching search. The rate is an estimate when concurrent
clients on the same surface retrieve the same reference.

### Keyword and vector index parity

`/api/v1/stats` retains its existing keyword counts and adds
`collection_parity` with vector count, keyword count, parity status and drift
fraction for each enabled collection. A keyword-only collection has no
vector count. Health reports `degraded` above 1% count drift. Both probes
read persisted Chroma 1.4.1 SQLite metadata without opening vector segments.

```bash
knowledgeforge index reconcile --dry-run
knowledgeforge index reconcile --dry-run --collection discoveries
knowledgeforge index reconcile
```

The dry run compares IDs without changing index rows. The write command
copies missing rows to the keyword index and removes orphan keyword IDs.
Vector data is the source of truth. Back up the keyword database before a
live reconcile and run the backfill while indexing and agent writes are
quiesced. Engine startup reconciles the small note collections
automatically. Code and conversation reconciliation use the explicit
command. Disabled and keyword-only collections are excluded from repair.

### Project metadata for vector search

Before activating Phase 3 on an existing store, back up Chroma and run
the metadata-only migration with competing writers stopped. Use the same
config as the search services. The migration neither reads embeddings nor
regenerates them. It skips disabled and keyword-only collections.

```bash
knowledgeforge index normalize-projects --dry-run
knowledgeforge index normalize-projects
knowledgeforge index normalize-projects --dry-run
```

The migration adds `project_norm` to existing vector records with project
metadata. New vector records populate it on write. The final dry run
should report zero pending changes. Keyword search can normalize the
existing project column in SQL.

The lexical relevance fallback uses document frequencies from FTS5. For a
low-cosine or keyword-only hit, matched rare terms must contribute at least 25% of
the full query’s IDF mass to qualify for ranking. The rarity limit is 1% of indexed
documents with an eight-document minimum for small indexes and a default
ceiling of 470 documents (`search_rescue_max_df_count`). Common and unseen query
terms count toward the denominator. Identifiers split by the FTS tokenizer
use exact phrase document frequency. This uses a connection-local FTS
vocabulary and does not require an index migration. The rarity threshold moves with
the number of indexed rows up to that ceiling. Re-run the no-answer set after a large index
change and recalibrate with `scripts/search_eval/floor_eval.py --calibrate`
if the no-answer gate fails.


Notes and code have independent candidate budgets in default search.
They share BM25 corpus statistics and the floor's term frequencies.
Large code-index changes can shift note ranks. Check the eval's
note-only measures after those changes.

### Project aliases

Set `project_aliases` to the approved spellings and canonical names. The
engine accepts aliases for project searches and canonicalizes newly
stored project names. After taking backups and stopping competing
writers, preview the stored metadata changes with
`knowledgeforge index migrate-aliases`. Apply them with
`knowledgeforge index migrate-aliases --apply`, then repeat the preview
to check it reports zero changes. The migration preserves note IDs and
embeddings. It stops before writing if canonicalization would collide
with another memory card's deduplication hash.

## MCP API backend (Phase 5a/5e)

The default MCP backend delegates to the loopback REST API on port 8742. MCP
retains its tool schemas and formats the REST results for agents. The API owns
the persistent vector store. The lightweight watcher and the scheduled ingest
queue already use REST.

All routes below are under `/api/v1`. The search envelope and formatted project
context require a direct loopback connection.

| MCP tool | REST route |
|---|---|
| search_knowledge | POST /search_knowledge/envelope |
| get_knowledge_context | POST /context |
| store_discovery | POST /discoveries |
| search_semantic_memory | POST /semantic-records/search |
| list_semantic_memory | GET /semantic-records |
| store_memory_card | POST /memory-cards |
| search_memory_cards | POST /memory-cards/search |
| list_memory_cards | GET /memory-cards |
| answer_memory_cards | POST /memory-cards/answer |
| get_memory_card_audit | GET /memory-cards/audit |
| get_semantic_audit | GET /semantic-records/audit |
| suggest_semantic_promotions | POST /semantic-records/suggest-promotions |
| generate_project_overview | POST /semantic-records/generate-overview |
| bootstrap_project_semantic_coverage | POST /semantic-records/bootstrap-project |
| get_project_context | GET /projects/context |
| list_projects | GET /projects |
| ingest_path | POST /ingest |
| get_discoveries | GET /discoveries |
| search_conversations | POST /conversations/search |
| read_conversation | GET /conversations/{session_id} |
| import_ob1_thoughts | POST /bridge/ob1/import |
| export_discoveries_to_ob1 | POST /bridge/ob1/export |

For deployment, install the tracked
`systemd/knowledgeforge-mcp.service.d/10-api-backend.conf` under the user
systemd unit directory, reload systemd, and restart MCP with the watchdog
paused. Archive `~/.config/knowledgeforge/config.yaml` with a dated suffix
after checking callers use the repository config. Leave the secrets loader
and its files in place. Start a fresh stdio session to verify the new
`.mcp.json`. Check with
`lsof ~/.local/share/knowledgeforge/chromadb/chroma.sqlite3` after search and
verify the surviving holder belongs to the API unit.

For direct maintenance scripts under `scripts/`, stop the watchdog and ingest
queue timers and the services that open the store before running maintenance.
Verify there are no remaining file holders. With the API stopped, an isolated
MCP session can explicitly use `KNOWLEDGEFORGE_MCP_BACKEND=engine` and the
repository config. End that session before restoring service. The default
backend reports an unreachable API without opening the local store.

For scratch MCP HTTP tests on this host, launch the server with
`python -c 'from knowledgeforge.interfaces.mcp_server import main; main()'`
and set scratch ports explicitly. The live watchdog matches the standard
`python -m knowledgeforge.interfaces.mcp_server` command line and reaps
matching processes other than its service PID. The watchdog journal
identified its kills of scratch PIDs 2776104 and 2788209 during the first
M5a benchmarks.

The explicit engine backend opens the vector store in the MCP process.
Running it alongside the API restores multiple owners. Stop the API
and quiesce other owners before using this escape hatch on the same store.

When an ingest (300 s for a file or 600 s for a project) or memory-card
answer (300 s) exceeds the MCP client's response timeout, the tool
reports that the operation may still be running. A response timeout does
not cancel the server's work.

MCP dispatch runs up to eight tool bodies concurrently per server
process. API mode shares one HTTPX client across those workers. HTTPX
supports sharing its synchronous client between threads, and its pool
allows eight simultaneous connections and eight idle keep-alives.
Per-call payloads and headers stay local to each request. When using
the explicit engine backend, one lock serializes the tool bodies
inside that process. The lock does not coordinate ownership with the
REST API or other embedded MCP processes.

On the frozen corpus the API sustained roughly three searches per second
across four MCP sessions. Concurrent requests avoid blocking behind a
single slow tool, while CPU contention still raises per-call latency.

## Cached index health and API watchdog

The API accepts searches while it warms enabled vector collections
in the background. Health remains `warming` until the first sample
completes. The warm-up uses stored embeddings and checks every
distinct `project_norm` filter. Empty and keyword-only collections
are reported without opening a vector segment. Parity and last-hour
telemetry refresh every five minutes by default
(`health_parity_refresh_seconds`). Full filter checks run at startup
and then hourly by default (`health_vector_refresh_seconds`). A warm
pass on the current index takes about 17 seconds and will grow with
the code index. Re-measure it after the code index rebuild. Health serves the latest snapshot without acquiring the
keyword-index lock. The error rate counts searches with at least one
failed leg, including recovered fallback errors.

When deployed, the watchdog's post-check starts an inactive API and
records an unavailable or degraded health result in its journal.
A running degraded API stays up. Warm-up is healthy for ten minutes.
The same degradation logs once, then
at most hourly. Recovery writes one journal line. This uses the
journal and the server-health report.

The M5i drop-in uses the gateway's environment files and configuration loader
for Telegram. The watchdog sends to the gateway owner chat when health changes
to degraded or unavailable and when it recovers. Unavailable requires two
consecutive failed checks. Warm-up sends nothing. A continuing bad state can
repeat every six hours. Telegram failures are recorded in the journal and
leave the health check running. The Telegram state file lives separately from
the journal throttle under the systemd user runtime directory. The explicit
`--notify-enabled` mode sends the one-time installation message.

Install the tracked `systemd/knowledgeforge-mcp-watchdog.service.d/10-api-health.conf`
after approval. Back up `/home/bsdev/server-health/health-check.sh` with
a dated suffix before adding MCP and the KnowledgeForge health check.
The existing iptables chain check stays pending owner review. The
noninteractive check requires sudo authorization.

## Offline vector integrity and repair

`knowledgeforge index check-vectors` checks whether every persisted
ID has a fetchable embedding. Quiesce the API and other vector owners
first. `knowledgeforge index repair-vectors` previews missing IDs and
stored document hashes. After a verified Chroma backup and migration
approval, `--apply` embeds the stored documents with the configured
provider, upserts complete records under their existing IDs, and
re-fetches repaired IDs. Run `check-vectors` again before starting the
API. The commands leave the keyword index and memory registry alone.

The application sends metadata and its embedding together on a new
Chroma write. A provider failure can leave a registry-only memory
card because the registry is written first, but it does not itself
create a Chroma metadata-only row. Partial persistence inside Chroma
cannot be ruled out. The affected May import dates do not prove the
mechanism. The on-demand inventory and periodic project-filter
self-tests detect the problem if it recurs.

Search retries a query embedding once for a transport error or a
provider HTTP 5xx. If an embedding is unavailable, the response uses
the existing keyword ranking and relevance floor, reports low
confidence, and explains that vector search was unavailable. The
original error remains in the query log. `knowledgeforge queries stats`
reports `keyword_only_responses` for these degraded responses.

## Maintenance and rollback quick reference

Run the offline index commands from `/home/bsdev/knowledgeforge` with
its service virtualenv and canonical config. Pause the watchdog and
ingest timers, stop the watcher and API, and stop any MCP process using
the engine backend. MCP can stay up in API-client mode. Verify with
`lsof` that Chroma, keyword SQLite and the registry have no holders
before opening them, including for a dry run.

```bash
export KNOWLEDGEFORGE_CONFIG=/home/bsdev/knowledgeforge/config.yaml
kf=/home/bsdev/knowledgeforge/.venv/bin/knowledgeforge
"$kf" index reconcile --dry-run
"$kf" index normalize-projects --dry-run
"$kf" index check-vectors
"$kf" index repair-vectors --dry-run
```

`reconcile` repairs missing or orphan keyword rows and
`normalize-projects` backfills filter metadata when run without
`--dry-run`. `check-vectors` exits 1 on missing embeddings.
`repair-vectors --apply` re-embeds the stored documents under their
existing IDs. Take and verify the appropriate backups before applying
a repair. Recheck parity, vector inventory and health after maintenance.
Start the API and wait for its listener before starting the watcher or
restarting MCP, then resume the timers.

The live MCP watchdog matches the exact service interpreter command
`/home/bsdev/knowledgeforge/.venv/bin/python -m knowledgeforge.interfaces.mcp_server`.
It preserves the systemd MCP MainPID, sends TERM to the other matches,
waits one second, and sends KILL to survivors. For scratch use an
isolated data directory and launch the MCP main function via `python -c`.
The explicit `KNOWLEDGEFORGE_MCP_BACKEND=engine` escape hatch opens
the stores directly. Use it with isolated data or while the API and
all other owners are stopped, and exit before reopening the API.

For floor recalibration, use the disposable frozen corpus and preserved
query cache. Replay all negatives after a large index change. If the
gate fails, use the even-query calibration and read the selected fraction and share from the calibration report. In a
disposable worktree, set those values in its config before running the
full replay, including the held-out probes and grade-2 survival. The current gate is mean at most 1, maximum at most 3, and all
low confidence on the negatives. Review any config change before deploy.

```bash
export PYTHONPATH="$PWD/src"
cache="$HOME/.local/share/knowledgeforge/search-eval-query-vectors.json"
out="$(mktemp -d)"
py=/home/bsdev/knowledgeforge/.venv/bin/python
"$py" scripts/search_eval/floor_eval.py --calibrate \
  --cache "$cache" --output "$out/floor-calibration-review.json"
jq .selected "$out/floor-calibration-review.json"
# Apply the selected settings to the disposable worktree config before the replay.
"$py" scripts/search_eval/floor_eval.py --default-collections \
  --cache "$cache" --output "$out/floor-full-review.json"
```

The frozen snapshot and eval corpus from 2026-12-03 were deleted on 2026-12-04 at the
owner's request (see "Artifacts removed" below). Before running the eval again, capture a
new snapshot with `scripts/search_eval/corpus.py capture` and `seal` while the services are
stopped, and point `SNAPSHOT` in that script at it. The query vectors for the 78 fixture
queries, the 20 no-answer probes and the symbol probes are kept in the cache file above.
Numbers from a new snapshot are not comparable with the recorded ones, because the notes
have changed since.

### Rollback tags

All tags below use the `pre-search-quality-` prefix. For a code
rollback, verify a clean checkout, pause the watchdog, reset local
`master` to the chosen tag and restart the affected services in the
order above. Pause the ingest timer and quiesce all owners for data
restores. The backups below are under
`~/.local/share/knowledgeforge/backups/` unless an absolute path is
given. A backup restore discards intervening writes. Use the reviewed
cutover procedure and preserve current note data if writes have
resumed. The machine changelog has the exact cutover records.

| Tag suffix | Cutover being undone | Additional rollback steps |
|---|---|---|
| `m1` | Query log | Restart API, MCP and gateway. The log is additive. |
| `m2` | Keyword backfill | If restoring the pre-window state, restore keyword SQLite from `20261203-pre-m2-backfill/` with the database closed. |
| `m3` | Fusion and metadata normalization | Pre-window Chroma and keyword SQLite are in `20261203-pre-m3-normalize/`. |
| `m4` | MCP payload | Restart API and MCP. No store restore. |
| `m5a` | API-only ownership | Remove `10-api-backend.conf`, restore the legacy user config from its dated M5a copy and run `daemon-reload` before restarting. |
| `hotfix-m3` | Filter fallback | Restart API. No store restore. |
| `repair` | Missing vector repair | Within a failed repair window, restore only Chroma from `20261203-pre-vector-repair-2/`. |
| `m4b` | Alias migration | Pre-window Chroma, keyword SQLite and registry are in `20261203-pre-alias-migration/`. Restore them together only under the cutover rollback procedure. |
| `m5cg` | Watcher and health checks | Remove `10-api-health.conf`, restore `/home/bsdev/server-health/health-check.sh.bak-20261203-pre-knowledgeforge-health`, run `daemon-reload` and restart API, MCP and watcher. |
| `m5bd` | Code rebuild | During the offline window only, restore Chroma and keyword SQLite from `20261203-pre-code-rebuild/`. Once writes resume, keep the note stores live and recover forward. With separate approval, the code-only export in that backup can restore the old code records. |
| `m5i` | Telegram watchdog alerts | Restore the previous drop-in from the private audit directory's `m5i-previous-10-api-health.conf`, run `daemon-reload` and restart API and watcher. |
| `m5h` | Ranking correction and language ingest | Restart API, MCP and watcher for ranking rollback. To roll back only the language ingest, remove `.cs` and `.kt` from `code_extensions`, reload API and watcher, and let reconciliation delete those chunks. |

See the [machine changelog](/home/bsdev/reports/agents-changelog.md)
for backup manifests, rollback evidence and the service timing records.

### Artifacts removed

On 2026-12-04, at the owner's request, every `20261203-*` directory under
`~/.local/share/knowledgeforge/backups/`, the older backups from February and April, the
frozen eval corpus, the failed-repair copy of the vector store and the private audit
directory were deleted. The tags above still roll back code. The data restores named in
the table are no longer possible: after a code rollback the stores stay as they are, and
recovery is forward (`index reconcile`, `check-vectors`, `repair-vectors`, and the daily
reconciliation for code). Take a fresh backup before any future migration.
