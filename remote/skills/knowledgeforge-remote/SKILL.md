---
name: knowledgeforge-remote
description: Use the shared KnowledgeForge service from a remote PC on the same Tailscale tailnet. Query durable semantic memory before rediscovering context, verify important results against current source, and never use a public KnowledgeForge URL.
---

# KnowledgeForge Remote

Use the configured `knowledgeforge` MCP server as the shared memory layer for
remote workstations.

## Connection contract

- The server is reachable only on the tailnet at
  `http://100.115.155.120:8744/mcp`.
- Never substitute `ligthwarriorworld.lol`, Tailscale Funnel, a public IP, or
  an Internet tunnel.
- The remote installer provides the MCP wrapper. A fixed station uses its own
  enrolled P-256 machine identity and short-lived OAuth tokens; transitional
  clients may still use `X-Auth`. Neither credential belongs in MCP JSON,
  chat, logs, or memory.
- Do not invoke the OAuth helper directly unless diagnosing a connection. The
  installed wrapper refreshes the token and must remain the configured MCP
  command.
- If the MCP server is unavailable, report the connection failure. Do not
  claim that a query or write succeeded.

## Retrieval

1. Call `search_knowledge(query, project)` at the start of a task. Put the
   specific things in the query: function and file names, error text, host
   names. Pass `project` when you know which system the question is about.
2. Read `confidence` and `note` first. `low` with no results means nothing
   relevant is stored: rephrase once, then move on. It is not a failed search.
3. Results are stored notes first (memory cards, discoveries, facts,
   runbooks), then up to two source-code matches. `similarity` and
   `matched_terms` are the evidence; `score` only orders the results.
4. `truncated: true` means the note is longer than shown. Open it with
   `get_knowledge_context(file_path=<the result's ref>)`.
5. For code only, pass `collections="codebase"`. For past sessions, use
   `search_conversations`.
6. Verify high-impact or drift-prone claims against current code/config.

## Write rules

- Store findings with `store_discovery(content, context, project, category,
  severity)`: one finding per note, readable on its own.
- Store only durable, reusable knowledge.
- Keep entries atomic and attach the correct project.
- Never store credentials, private keys, tokens, full environment files, raw
  credential-bearing logs, or large transcript dumps.
- Mark uncertain or historical material as unverified/historical rather than
  current truth.

## Health and failure handling

The operator health check is
`http://100.115.155.120:8744/auth/health`. It is a connectivity check, not
proof that a specific MCP tool call succeeded. If tools fail, distinguish
tailnet reachability, authentication, and upstream MCP errors in the report.
