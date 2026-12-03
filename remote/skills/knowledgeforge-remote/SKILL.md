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

## Retrieval order

1. Search semantic memory for the project/topic.
2. Prefer active facts, runbooks, project overviews, and memory cards.
3. Fall back to documents, codebase, discoveries, and conversations only when
   the semantic layer does not answer the question.
4. Verify high-impact or drift-prone claims against current code/config.

## Write rules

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
