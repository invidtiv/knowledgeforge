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
documents with an eight-document minimum for small indexes. Common and unseen query
terms count toward the denominator. Identifiers split by the FTS tokenizer
use exact phrase document frequency. This uses a connection-local FTS
vocabulary and does not require an index migration.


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
