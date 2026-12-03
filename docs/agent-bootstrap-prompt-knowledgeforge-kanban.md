# Remote Agent Bootstrap - VK, KnowledgeForge, and OB1 MCP

Use this document as the prompt/instruction set for an agent running on a
different server that already has Tailscale access. The agent does not need SSH
access to bsdev and should not depend on bsdev filesystem paths.

The goal is to connect the remote agent to:

- Veritas Kanban through the `vk` CLI
- KnowledgeForge through its remote MCP gateway
- OB1/Open Brain through its Supabase-hosted MCP server

---

## Copy-paste prompt

You are an agent running on a remote dev station with Tailscale access. Bootstrap
your own environment so you can use Veritas Kanban, KnowledgeForge, and
OB1/Open Brain without SSHing into bsdev.

Do not assume access to bsdev local folders. Do not configure bsdev loopback
URLs. Use only the Tailscale or public endpoints below.

### Operator-provided secrets

The operator must provide these through a secure channel. Never paste them into
chat, `TOOLS.md`, `MEMORY.md`, Kanban comments, or source files.

- `VK_API_KEY` - Veritas Kanban API key
- `KNOWLEDGEFORGE_X_AUTH_SECRET` - KnowledgeForge remote gateway shared secret
- `KNOWLEDGEFORGE_BEARER_TOKEN` - optional KnowledgeForge JWT if the operator
  has already issued one
- `OB1_MCP_CONNECTION_URL` - full Open Brain MCP URL with `?key=...`, or else
  `OB1_MCP_SERVER_URL` plus `OB1_MCP_ACCESS_KEY`

### Public and Tailscale endpoints

Veritas Kanban:

- Primary UI/API base: `http://vmi2916953.tail652dda.ts.net:3001`
- Fallback Tailscale IP base: `http://100.115.155.120:3001`
- API base path: `/api/v1`
- Port `3001` is plain HTTP. Do not use HTTPS on this port.
- Do not use `https://babysharkstech.site/kanban`; it is not the live board.

KnowledgeForge MCP:

- Primary Tailscale MCP URL: `http://100.115.155.120:8744/mcp`
- Primary Tailscale health URL:
  `http://100.115.155.120:8744/auth/health`
- Fallback Tailscale MCP URL: `http://100.115.155.120:8744/mcp`
- Fallback Tailscale health URL: `http://100.115.155.120:8744/auth/health`
- No public KnowledgeForge MCP URL is assumed in this bootstrap.

OB1/Open Brain MCP:

- OB1 is not served from bsdev.
- OB1 core MCP is a Supabase Edge Function:
  `https://YOUR_PROJECT_REF.supabase.co/functions/v1/open-brain-mcp`
- The connection URL normally includes the access key:
  `https://YOUR_PROJECT_REF.supabase.co/functions/v1/open-brain-mcp?key=YOUR_ACCESS_KEY`
- If using a header instead, the header is `x-brain-key: YOUR_ACCESS_KEY`.

### Source references

Only clone source repos when you need implementation context or exact setup
files. Otherwise use the MCP/API endpoints directly.

```bash
git clone https://github.com/invidtiv/knowledgeforge.git
cd knowledgeforge
git checkout 4b6c14ce51b51b5107d890583de4c2b9e60bc91a
```

```bash
git clone https://github.com/invidtiv/veritas-kanban.git
cd veritas-kanban
git checkout 65c40028cf0626340e6d00566a4c84f7ddfa1bc3
```

```bash
git clone https://github.com/NateBJones-Projects/OB1.git
cd OB1
git checkout 7bbc37e274d1b3cbfbd35049f7174a46042765e9
```

Useful OB1 docs after cloning:

- `docs/01-getting-started.md`
- `primitives/remote-mcp/README.md`
- `docs/05-tool-audit.md`
- `server/index.ts`

### Update your OpenClaw workspace files

OpenClaw usually loads `TOOLS.md` and `MEMORY.md` from its own workspace on this
remote machine. If you are not sure where that is, inspect your OpenClaw config
or use your remote default workspace.

Add this to your remote agent's `TOOLS.md`. Do not include secret values.

```markdown
## Remote bsdev Services

### Veritas Kanban

- CLI: `vk`
- Primary base URL: `http://vmi2916953.tail652dda.ts.net:3001`
- Fallback base URL: `http://100.115.155.120:3001`
- Required env vars:
  - `VK_API_URL`
  - `VK_API_KEY`
- Port `3001` is HTTP only.

### KnowledgeForge

- Primary MCP URL on Tailscale: `http://100.115.155.120:8744/mcp`
- Fallback MCP URL on Tailscale: `http://100.115.155.120:8744/mcp`
- Required env var:
  - `KNOWLEDGEFORGE_X_AUTH_SECRET`
- Optional env var:
  - `KNOWLEDGEFORGE_BEARER_TOKEN`
- Use the MCP tools for semantic/project memory before rediscovering context.

### OB1/Open Brain

- MCP server pattern:
  `https://YOUR_PROJECT_REF.supabase.co/functions/v1/open-brain-mcp`
- Connection URL pattern:
  `https://YOUR_PROJECT_REF.supabase.co/functions/v1/open-brain-mcp?key=...`
- Core tools:
  - `search_thoughts`
  - `list_thoughts`
  - `thought_stats`
  - `capture_thought`
- Store the real connection URL or access key only in your MCP client secrets or
  environment, not in this file.
```

Add this to your remote agent's `MEMORY.md`.

```markdown
## Remote Service Rules

- Use Veritas Kanban for tracked work. Check for an existing task, create one if
  needed, run `vk begin`, and close with `vk done`.
- Use KnowledgeForge for reusable project context and operational memory before
  rediscovering from source.
- Use OB1/Open Brain for user-level persistent thoughts and cross-client memory.
- Never store API keys, access keys, bearer tokens, cookies, or service-role keys
  in memory files, Kanban comments, KnowledgeForge records, OB1 thoughts, or
  chat.
- If source context is needed, clone the GitHub repo and checkout the pinned
  commit from the bootstrap prompt rather than relying on bsdev filesystem
  paths.
```

### Veritas Kanban setup

Install the CLI if needed:

```bash
npm install -g veritas-kanban-cli
```

Set env vars in the shell profile used by your agent runner:

```bash
export VK_API_URL="http://vmi2916953.tail652dda.ts.net:3001"
export VK_API_KEY="<provided-securely>"
```

If the Tailscale hostname does not resolve, use the fallback:

```bash
export VK_API_URL="http://100.115.155.120:3001"
```

Smoke test:

```bash
printf 'VK_API_URL=%s\n' "$VK_API_URL"
printf 'VK_API_KEY=%s\n' "${VK_API_KEY:+SET}"
curl -fsS "$VK_API_URL/health"
command -v vk
vk summary
vk project list
```

Expected:

- `VK_API_KEY=SET`
- `/health` returns JSON
- `vk summary` returns board counts
- `vk project list` returns projects

Minimal workflow:

```bash
vk list --status in-progress
vk list --status todo

TASK_ID=$(vk create "Clear task title" \
  --type code \
  --priority medium \
  --project openclaw \
  --description "Objective:
What needs to be achieved.

Scope:
What is in scope and out of scope.

Constraints:
Important limits, credentials, and operational risks.

Expected outputs:
Files, code, docs, or handoff expected.

Acceptance criteria:
How success is validated.

Done criteria:
What must be true to close the task." \
  --json | jq -r '.id')

vk begin "$TASK_ID"
vk comment "$TASK_ID" "Progress: useful milestone"
vk done "$TASK_ID" "Completion summary with validation."
```

### KnowledgeForge MCP setup

Set the remote endpoint and secret:

```bash
export KNOWLEDGEFORGE_MCP_URL="http://100.115.155.120:8744/mcp"
export KNOWLEDGEFORGE_X_AUTH_SECRET="<provided-securely>"
export KNOWLEDGEFORGE_BEARER_TOKEN=""
```

If the Tailscale hostname does not resolve, use the fallback IP:

```bash
export KNOWLEDGEFORGE_MCP_URL="http://100.115.155.120:8744/mcp"
```

Health check:

```bash
curl -fsS "${KNOWLEDGEFORGE_MCP_URL%/mcp}/auth/health"
```

Create a wrapper so MCP configs do not need to contain secrets:

```bash
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/knowledgeforge-mcp" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

: "${KNOWLEDGEFORGE_MCP_URL:?set KNOWLEDGEFORGE_MCP_URL}"
: "${KNOWLEDGEFORGE_X_AUTH_SECRET:?set KNOWLEDGEFORGE_X_AUTH_SECRET}"

args=(
  -y
  mcp-remote
  "$KNOWLEDGEFORGE_MCP_URL"
  --transport
  http-only
  --header
  "X-Auth: ${KNOWLEDGEFORGE_X_AUTH_SECRET}"
)

if [[ -n "${KNOWLEDGEFORGE_BEARER_TOKEN:-}" ]]; then
  args+=(--header "Authorization: Bearer ${KNOWLEDGEFORGE_BEARER_TOKEN}")
fi

exec npx "${args[@]}"
EOF
chmod +x "$HOME/.local/bin/knowledgeforge-mcp"
```

Register that wrapper in your MCP-capable client. Generic JSON shape:

```json
{
  "mcpServers": {
    "knowledgeforge": {
      "command": "knowledgeforge-mcp",
      "args": []
    }
  }
}
```

Make sure the directory where you created the wrapper is on the agent runner's
`PATH`.

If your client can safely pass environment variables and headers directly, this
is the equivalent command:

```bash
npx -y mcp-remote "$KNOWLEDGEFORGE_MCP_URL" \
  --transport http-only \
  --header "X-Auth: $KNOWLEDGEFORGE_X_AUTH_SECRET"
```

If the gateway requires a Bearer token, ask the operator to approve or issue
one, then set:

```bash
export KNOWLEDGEFORGE_BEARER_TOKEN="<provided-securely>"
```

Use these KnowledgeForge tools first:

- `search_semantic_memory` - curated facts, runbooks, and project overviews
- `list_semantic_memory` - list known semantic records
- `get_semantic_audit` - inspect memory coverage and quality
- `search_knowledge` - search indexed code, documents, discoveries and notes. Pass the known project. Read the response confidence and note before the ranked results.
- `get_knowledge_context` - open the full note or source range using a result’s `ref` as `file_path`.
- `get_project_context` - retrieve a project overview
- `store_discovery` or `store_memory_card` - store durable, non-secret findings

KnowledgeForge memory hygiene:

- Prefer semantic memory before raw conversations.
- Verify high-impact claims against source when source is available.
- Store only durable, useful, non-sensitive discoveries.
- Do not store secrets or transient debug noise.

### OB1/Open Brain MCP setup

OB1 is a separate Supabase-hosted MCP server. It is not accessed through the
bsdev Tailscale host.

The operator should provide either:

```bash
export OB1_MCP_CONNECTION_URL="https://YOUR_PROJECT_REF.supabase.co/functions/v1/open-brain-mcp?key=YOUR_ACCESS_KEY"
```

or:

```bash
export OB1_MCP_SERVER_URL="https://YOUR_PROJECT_REF.supabase.co/functions/v1/open-brain-mcp"
export OB1_MCP_ACCESS_KEY="<provided-securely>"
```

For clients that support a remote MCP URL directly, use the full
`OB1_MCP_CONNECTION_URL`.

For stdio-only MCP clients, prefer a wrapper:

```bash
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/ob1-mcp" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

if [[ -n "${OB1_MCP_CONNECTION_URL:-}" ]]; then
  exec npx -y mcp-remote "$OB1_MCP_CONNECTION_URL"
fi

: "${OB1_MCP_SERVER_URL:?set OB1_MCP_SERVER_URL or OB1_MCP_CONNECTION_URL}"
: "${OB1_MCP_ACCESS_KEY:?set OB1_MCP_ACCESS_KEY or OB1_MCP_CONNECTION_URL}"

exec npx -y mcp-remote "$OB1_MCP_SERVER_URL" \
  --header "x-brain-key: ${OB1_MCP_ACCESS_KEY}"
EOF
chmod +x "$HOME/.local/bin/ob1-mcp"
```

Generic MCP client config:

```json
{
  "mcpServers": {
    "open-brain": {
      "command": "ob1-mcp",
      "args": []
    }
  }
}
```

Make sure the directory where you created the wrapper is on the agent runner's
`PATH`.

For Codex-style TOML config, the direct connection pattern is:

```toml
[mcp_servers.open-brain]
command = "npx"
args = [
  "-y",
  "mcp-remote",
  "https://YOUR_PROJECT_REF.supabase.co/functions/v1/open-brain-mcp?key=YOUR_ACCESS_KEY"
]
startup_timeout_sec = 30
```

Use OB1 tools this way:

- `search_thoughts` - find prior thoughts by meaning. Use this when asking what
  the user has said, decided, preferred, or remembered before.
- `list_thoughts` - browse recent thoughts, optionally filtered by type, topic,
  person, or days.
- `thought_stats` - inspect totals, types, top topics, and people.
- `capture_thought` - save a durable user-level memory. Capture only approved,
  useful, non-secret information.

Do not use OB1 as a codebase source of truth. If you need implementation files,
clone the GitHub repo and checkout the pinned commit above.

### Final smoke-test checklist

Run these from the remote machine and report only non-secret output:

```bash
printf 'VK_API_URL=%s\n' "$VK_API_URL"
printf 'VK_API_KEY=%s\n' "${VK_API_KEY:+SET}"
curl -fsS "$VK_API_URL/health"
vk summary
```

```bash
printf 'KNOWLEDGEFORGE_MCP_URL=%s\n' "$KNOWLEDGEFORGE_MCP_URL"
printf 'KNOWLEDGEFORGE_X_AUTH_SECRET=%s\n' "${KNOWLEDGEFORGE_X_AUTH_SECRET:+SET}"
curl -fsS "${KNOWLEDGEFORGE_MCP_URL%/mcp}/auth/health"
```

```bash
printf 'OB1_MCP_CONNECTION_URL=%s\n' "${OB1_MCP_CONNECTION_URL:+SET}"
printf 'OB1_MCP_SERVER_URL=%s\n' "${OB1_MCP_SERVER_URL:-}"
```

Then start the MCP client and verify these tools are visible:

- KnowledgeForge: `search_semantic_memory`, `search_knowledge`,
  `store_discovery`
- OB1: `search_thoughts`, `list_thoughts`, `thought_stats`,
  `capture_thought`

If any connection fails, report the endpoint, HTTP status, and exact error text.
Do not reveal secret values.
