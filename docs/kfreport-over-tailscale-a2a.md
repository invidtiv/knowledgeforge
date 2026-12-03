# KFreport Over Tailscale with KnowledgeForge A2A

Use this guide when a remote agent connects over Tailscale and needs to produce
or execute a KFreport workflow using the KnowledgeForge A2A retrieval agents.

The key distinction:

- A2A is the context path. It returns sanitized KnowledgeForge context.
- KFreport import is the write path. It requires either a write-capable
  KnowledgeForge MCP session or a local shell/operator on `bsdev`.

The A2A gateway must not execute shell commands, read raw repositories, or run
the KFreport script directly. It only searches KnowledgeForge through isolated
agents and returns sanitized task artifacts.

## Endpoints

For a remote agent on the tailnet, use the direct Tailscale gateway:

- Base: `http://100.115.155.120:8744`

Agent cards:

- Documents: `$KF_BASE/.well-known/agents/documents.json`
- Memory Cards: `$KF_BASE/.well-known/agents/memorycards.json`
- Conversations: `$KF_BASE/.well-known/agents/conversations.json`
- OpenBrain placeholder: `$KF_BASE/.well-known/agents/openbrain.json`

Task endpoints:

- Documents: `$KF_BASE/a2a/documents/tasks`
- Memory Cards: `$KF_BASE/a2a/memorycards/tasks`
- Conversations: `$KF_BASE/a2a/conversations/tasks`
- OpenBrain: `$KF_BASE/a2a/openbrain/tasks`
- Legacy compatibility: `$KF_BASE/a2a/task`

Agent cards advertise the same direct Tailscale base. There is no public URL or
Internet fallback.

The legacy compatibility route accepts singular task bodies that contain
`acceptedAgent` and `message`. `acceptedAgent: "knowledgeforge"` maps to the
isolated `memorycards` project-digest agent. Prefer the per-agent task URLs for
new clients.

## Agent Choice

Use one isolated agent at a time:

- `documents`: project docs, runbooks, structured files indexed as documents.
- `memorycards`: durable project memory, including decisions, constraints,
  API contracts, resolutions, TODOs, file-path notes, and environment facts.
  Use this first for project questions.
- `conversations`: historical agent/chat memory.
- `openbrain`: reserved for future OpenBrain data; may be empty.

Do not ask one agent for another agent's collection. Cross-collection requests
are rejected by design.

## Telegram Approval Flow

Remote A2A calls require a Telegram-approved bearer token. Tokens are scoped to
one agent endpoint, IP-bound, and expire after 30 minutes.

`X-Auth` is not a substitute for the bearer token while
`legacy_x_auth_bypass_enabled` is false. In the normal A2A flow, a remote caller
first triggers Telegram approval, then retries with `Authorization: Bearer
<token>`.

1. Send the intended task request without `Authorization`.
2. The gateway returns `401 approval_required` with `request_id` and
   `status_url`.
3. The owner approves the request in Telegram.
4. Poll `$KF_BASE/auth/status/{request_id}`.
5. Use the returned token as `Authorization: Bearer <token>`.

Example bootstrap request:

```bash
export KF_BASE="http://100.115.155.120:8744"

curl -sS -i -X POST "$KF_BASE/a2a/documents/tasks" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": "kfreport-bootstrap-1",
    "method": "message/send",
    "params": {
      "message": {
        "role": "user",
        "messageId": "kfreport-bootstrap-1",
        "parts": [
          {
            "kind": "text",
            "text": "Find the current KnowledgeForge KFreport procedure and memory card rules."
          }
        ]
      }
    }
  }'
```

Poll after Telegram approval:

```bash
curl -sS "$KF_BASE/auth/status/<request_id>"
```

Then run the task with the approved token:

```bash
export KF_TOKEN="<approved bearer token>"

curl -sS -X POST "$KF_BASE/a2a/documents/tasks" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $KF_TOKEN" \
  -d '{
    "jsonrpc": "2.0",
    "id": "kfreport-docs-1",
    "method": "message/send",
    "params": {
      "message": {
        "role": "user",
        "messageId": "kfreport-docs-1",
        "metadata": {
          "project": "KnowledgeForge",
          "maxResults": 6,
          "minScoreThreshold": 0.35
        },
        "parts": [
          {
            "kind": "text",
            "text": "Summarize the KFreport JSON schema, card status rules, and what must not be stored."
          }
        ]
      }
    }
  }'
```

The JSON-RPC result is an A2A `Task`. Read
`result.artifacts[].parts[]` for the context packet. Text parts are for direct
use in the agent's reasoning; data parts contain structured result metadata.

## Remote KFreport Workflow

### 1. Gather only needed context

Ask focused questions. Good examples:

- "What are the current KFreport memory card status rules?"
- "What durable facts from this KnowledgeForge A2A gateway session should be
  recorded?"
- "Search conversations for the latest decision about A2A auth token TTL."
- "Find docs explaining the blocked-path and sanitizer rules."

Avoid broad requests like "show the repo" or "dump all docs." The gateway is
designed to return selected snippets, summaries, and source metadata only.

### 2. Build a KFreport payload

The remote agent should produce compact JSON in the KFreport shape:

```json
{
  "conversation_summary": {
    "title": "Short session title",
    "date": "2026-05-21",
    "projects_detected": ["KnowledgeForge"],
    "summary": "One concise paragraph about durable work done.",
    "key_takeaways": ["Reusable takeaway"]
  },
  "memory_cards": [
    {
      "type": "api_contract",
      "project": "KnowledgeForge",
      "title": "Short atomic title",
      "body": "Concrete reusable fact.",
      "why": "Why this matters later.",
      "status": "verified",
      "confidence": "high",
      "current_truth": true,
      "needs_repo_confirmation": false,
      "source": {
        "conversation_title": "Short session title",
        "conversation_date": "2026-05-21",
        "message_refs": []
      },
      "tags": ["a2a", "kfreport"]
    }
  ],
  "possible_conflicts": [],
  "discarded_noise": []
}
```

Keep cards atomic. Prefer fewer, durable cards over transcript summaries.

Allowed card types include:

- `decision`
- `constraint`
- `failed_attempt`
- `resolution`
- `todo`
- `api_contract`
- `data_schema`
- `security_rule`
- `user_preference`
- `environment`
- `command`
- `file_path`
- `blocker`
- `objective`
- `definition_of_done`

Common statuses:

- `verified`: confirmed by tests, source inspection, or user confirmation.
- `resolved`: fixed but not necessarily user-confirmed.
- `active_verified`: currently true and verified.
- `active_unverified`: useful but still needs confirmation.
- `open_unverified`: TODO or debt that remains open.
- `failed`: failed attempt that should not be repeated casually.
- `historical`: useful context, not current authority.
- `superseded`: replaced by newer information.

Never store secrets, tokens, passwords, private keys, raw `.env` content,
credential-bearing logs, or large raw transcripts.

### 3. Execute the write path

Choose exactly one write path.

#### Option A: Remote agent has KnowledgeForge MCP write tools

If the remote agent has a write-capable KnowledgeForge MCP session, use
`store_memory_card` once for each `memory_cards[]` item.

Map fields this way:

- `memory_type` <- `type`
- `project` <- `project`
- `title` <- `title`
- `body` <- `body`
- `why` <- `why`
- `status` <- `status`
- `confidence` <- `confidence`
- `tags` <- comma-separated `tags`
- `source_conversation` <- `source.conversation_title`
- `source_date` <- `source.conversation_date`
- `current_truth` <- `current_truth`
- `needs_repo_confirmation` <- `needs_repo_confirmation`

After storing, verify with `search_memory_cards` or `list_memory_cards`.

This path imports the cards, but it does not run the local KFreport helper
script. That is acceptable when the MCP tool is the approved remote write
surface.

#### Option B: Local shell or operator import on `bsdev`

If a local agent or operator has shell access on `bsdev`, import the full JSON
payload with the KFreport helper:

```bash
/home/bsdev/.codex/skills/kfreport/scripts/kfreport.py --input /tmp/kfreport.json
```

Or pipe it:

```bash
/home/bsdev/.codex/skills/kfreport/scripts/kfreport.py --input - <<'JSON'
{
  "conversation_summary": {
    "title": "Short session title",
    "date": "2026-05-21",
    "projects_detected": ["KnowledgeForge"],
    "summary": "One concise paragraph.",
    "key_takeaways": []
  },
  "memory_cards": [],
  "possible_conflicts": [],
  "discarded_noise": []
}
JSON
```

Verify locally:

```bash
/home/bsdev/knowledgeforge/.venv/bin/python -m knowledgeforge.interfaces.cli memory audit
```

#### Option C: A2A-only remote agent

If the remote agent only has A2A access, it cannot import KFreport records.
Return the completed KFreport JSON payload to the operator or to a local agent
that can use Option B.

Do not try to force execution through A2A. The A2A task runner is intentionally
limited to sanitized KnowledgeForge retrieval.

## Suggested Remote Agent Instruction

Use this as a compact instruction block for the remote agent:

```text
You are connecting to KnowledgeForge over Tailscale.
Use KF_BASE=http://100.115.155.120:8744. Do not use a public fallback.
Use isolated A2A agents for context only:
- memorycards first for project questions and durable project state
- documents for docs/runbooks
- conversations for historical session memory
- openbrain only when explicitly needed

Authenticate by triggering a Telegram approval on the relevant /a2a/{agent}/tasks endpoint,
poll /auth/status/{request_id}, then use Authorization: Bearer <token>.
Tokens last 30 minutes and are scoped to the approved agent.

For KFreport, gather focused context through A2A, create atomic memory_cards JSON,
and never store secrets or raw transcripts.
If you have KnowledgeForge MCP write tools, store each card with store_memory_card.
If you only have A2A, return the final KFreport JSON for local import on bsdev.
Do not attempt shell execution through the A2A gateway.
```

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `401 approval_required` | No bearer token yet | Approve in Telegram and poll `status_url` |
| `401 invalid_token` | Token expired or lost | Request a new approval |
| `403 ip_mismatch` | Token was issued for a different remote IP | Request a new approval from the current network |
| `403 scope_denied` | Token approved for a different agent | Request approval for the correct `/a2a/{agent}/tasks` endpoint |
| `400 agent_required` | Caller used broad `/a2a/tasks` | Use an isolated agent endpoint or the legacy `/a2a/task` shim |
| `remote_proxy_disabled` on `/a2a/task` | Gateway is older than the compatibility shim or the path was misspelled | Update/restart the auth gateway and confirm singular `/a2a/task` is registered |
| Empty OpenBrain result | Placeholder collection has no data yet | Use `documents` or `conversations` unless OpenBrain data exists |
| Need to import memory but only A2A is available | A2A is retrieval-only | Return KFreport JSON for local import or use MCP write tools |
