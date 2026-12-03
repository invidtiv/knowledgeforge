# KnowledgeForge A2A Retrieval Agents

KnowledgeForge exposes narrow A2A-style retrieval agents through the auth
gateway. Each agent owns one topic boundary; callers ask focused questions, the
gateway searches only that agent's configured collection, sanitizes the result
packet, persists an audited task, and returns/polls the task by id.

## Endpoints

- `GET /.well-known/agent.json` returns an agent directory.
- `GET /.well-known/agents/documents.json` returns the Documents Agent Card.
- `GET /.well-known/agents/memorycards.json` returns the Memory Cards Agent Card.
- `GET /.well-known/agents/conversations.json` returns the Conversations Agent Card.
- `GET /.well-known/agents/openbrain.json` returns the OpenBrain placeholder Agent Card.
- `GET /a2a/agents` lists available agents and task URLs.
- `POST /gpt/memorycards/start` starts the GPT Actions-safe memorycards
  approval flow. Body fields: `query`, optional `project`, optional `topic`.
  It returns `request_id` and never polls `/auth/status`.
- `POST /gpt/memorycards/query` accepts `query`, `request_id`, optional
  `project`, optional `topic`; it polls approval server-side, consumes the
  one-time bearer token only when present, immediately runs
  `/a2a/memorycards/tasks`, and never returns the bearer token.
- `POST /a2a/{agent_id}/tasks` creates a task or accepts A2A JSON-RPC
  `message/send`. Compact task body fields:
  - `task_id` optional client id; generated when absent.
  - `query` required text, or `message`/`messages` containing text parts.
  - `project` optional KnowledgeForge project filter.
  - `collections` optional subset of that agent's allowed collections.
  - `max_results` capped by gateway config.
- `POST /a2a/task` is a compatibility shim for legacy clients that send a
  singular task body with `acceptedAgent` and `message`. `acceptedAgent:
  "knowledgeforge"` maps to the isolated `memorycards` project-digest agent.
  Explicit `memorycards`, `documents`, `conversations`, and `openbrain` values
  are also accepted.
- `GET /a2a/{agent_id}/tasks/{task_id}` polls a persisted task.
- `GET /auth/status/{request_id}` polls a Telegram approval request.

Task requests can use the compact shape:

```json
{"message": "Find the Telegram approval flow"}
```

or an A2A-style message shape:

```json
{
  "message": {
    "role": "user",
    "parts": [{"type": "text", "text": "Find the Telegram approval flow"}]
  }
}
```

The same endpoint also accepts A2A Inspector-compatible JSON-RPC:

```json
{
  "jsonrpc": "2.0",
  "id": "inspect-1",
  "method": "message/send",
  "params": {
    "message": {
      "role": "user",
      "messageId": "inspect-message-1",
      "parts": [{"kind": "text", "text": "Find the Telegram approval flow"}]
    }
  }
}
```

The JSON-RPC response wraps the existing task runner result in an A2A v0.3
`Task` object with `kind: "task"`, `contextId`, `status`, and sanitized
artifact parts. Agent Cards include `defaultInputModes`, `defaultOutputModes`,
`preferredTransport: "JSONRPC"`, and bearer security metadata for
`a2a-inspector`.

For remote agents using these A2A endpoints to gather context for KFreport, see
[`kfreport-over-tailscale-a2a.md`](kfreport-over-tailscale-a2a.md).

Current agents:

- `documents`: searches only the `documents` collection.
- `memorycards`: searches only the `memory_cards` collection. Use this first
  for project questions because it returns durable decisions, constraints, API
  contracts, resolutions, TODOs, file-path notes, and environment facts as a
  sanitized digest.
- `conversations`: searches only the `conversations` collection.
- `openbrain`: searches only the `openbrain` collection, which is a placeholder
  for future data and may be empty.

The broad `/a2a/tasks` entrypoint intentionally rejects requests with
`agent_required`; callers must choose an isolated agent.

The singular `/a2a/task` compatibility route exists only for older clients. New
clients should use the isolated `/a2a/{agent_id}/tasks` URLs from the Agent
Cards.

The canonical base URL is the direct Tailscale endpoint
`http://100.115.155.120:8744`. The auth gateway binds only to that interface.
The former Nginx Proxy Manager host, Unix-socket bridge, and public domain are
retired and must not be used as fallbacks.

## Remote Auth Flow

1. A remote caller requests `POST /a2a/{agent_id}/tasks` without `Authorization`.
2. The gateway creates a pending session and sends the owner a Telegram approval.
3. The caller receives `401 approval_required` with `request_id` and `status_url`.
4. After the owner approves in Telegram, the caller polls `status_url`.
5. The first approved poll returns a bearer token.
6. The caller retries the same agent endpoint with `Authorization: Bearer <token>`.

GPT Actions clients should not call `/auth/status/{request_id}` directly,
because the first approved poll consumes the one-time bearer token. For GPT
Actions, call `/gpt/memorycards/start`, ask the owner to approve the returned
`request_id`, then call `/gpt/memorycards/query` with that same `request_id` and
the query. The wrapper polls approval and submits the authorized A2A task in one
server-side flow.

Bearer sessions are IP-bound and default to 30 minutes. After expiry, the caller
must request a new Telegram approval. Legacy direct `X-Auth` access is disabled
unless `KNOWLEDGEFORGE_AUTH_LEGACY_X_AUTH_BYPASS_ENABLED=true` is explicitly set.
When legacy bypass is disabled, an `X-Auth` header by itself does not authorize
A2A requests; the remote caller must use the Telegram-approved bearer token.
Bearer tokens issued by this flow are scoped to the approved A2A agent; a token
approved for `documents` does not authorize `conversations`. Remote raw MCP/REST
proxy access is denied by default.

## Retrieval Boundary

The A2A facade does not expose raw repository reads, shell access, code editing,
MCP tools, or arbitrary REST API access. It calls only the local
`/api/v1/search` endpoint and returns sanitized task artifacts. Requested
collections outside the selected agent's allowlist are rejected before search,
and returned results outside the agent's selected collection set are dropped.

## Safety Filters

Blocked source paths include `.env`, `secrets/`, `credentials/`,
`config/private/`, `keys/`, `tokens/`, private key files, SQLite/database dumps,
and SQL dumps.

Returned text is redacted for common secret shapes, including OpenAI keys,
GitHub tokens, Telegram bot tokens, Google API keys, JWTs, private keys,
database/Redis/Mongo connection strings, and high-entropy token-like strings.

Each A2A task stores:

- caller IP and user agent
- owning auth session id when remote
- requested query
- task response JSON
- source paths included in the sanitized response
- blocked paths and redaction counts
