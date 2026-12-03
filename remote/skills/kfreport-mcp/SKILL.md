---
name: kfreport-mcp
description: Extract and ingest durable session memory through the configured private KnowledgeForge MCP connection. Use at the end of meaningful remote work or when the user asks for KFreport/session-memory ingestion.
---

# KFreport MCP

Turn the current session into a small set of durable KnowledgeForge memory
cards. Use the configured MCP tools; remote PCs must not depend on the server's
filesystem, virtual environment, or local CLI.

## Private connection prerequisite

- The installed MCP connection targets
  `http://100.115.155.120:8744/mcp` over Tailscale.
- Fixed stations authenticate through their installed machine-OAuth wrapper;
  never request, display, or store the private-key state or access token.
- Do not use public domains, public IPs, Funnel, or another tunnel as a
  fallback.
- If the KnowledgeForge tools are unavailable, do not fake ingestion. Report
  the blocker and retain the proposed cards in the final response for retry.

## Required MCP tools

- `store_memory_card`: store one atomic card per call.
- `get_memory_card_audit`: verify that the server accepted the cards.
- `search_memory_cards`: check for likely duplicates when appropriate.
- `list_memory_cards`: optionally inspect recent project cards.

## Non-negotiables

- Store reusable decisions, constraints, fixes, failures, contracts, TODOs,
  and verified environment facts—not the transcript.
- Never store secrets, tokens, passwords, private keys, full environment
  files, or credential-bearing logs.
- Prefer 0–8 high-quality cards for a normal task.
- Do not mark inferred or historical information as current truth.
- If nothing durable happened, say so and skip ingestion.

## Workflow

1. Review the completed session.
2. Select only facts that will help a future agent continue work or avoid a
   repeated mistake.
3. Search for nearby cards if duplication is plausible.
4. Call `store_memory_card` once per atomic card.
5. Call `get_memory_card_audit` and report the verified card count.

## Field rules

Use these card types when applicable: `decision`, `constraint`,
`failed_attempt`, `resolution`, `todo`, `api_contract`, `data_schema`,
`security_rule`, `user_preference`, `environment`, `command`, `file_path`,
`blocker`, `objective`, and `definition_of_done`.

Use a status that reflects evidence:

- `active_verified` or `verified`: confirmed in current source/tests/runtime.
- `active_unverified` or `open_unverified`: useful but still needs checking.
- `historical`: context only.
- `resolved`: a fixed problem.
- `failed`: an attempt not to repeat casually.
- `superseded`: replaced by a newer fact.

Set `current_truth=true` only for current, verified facts. Otherwise use
`current_truth=false` and normally `needs_repo_confirmation=true`.

For every card provide:

- `memory_type`, `title`, `body`, `project`, and `why`
- `status`, `confidence`, and comma-separated `tags`
- `source_conversation` and `source_date`
- `current_truth` and `needs_repo_confirmation`

## Final report

Report how many cards the audit confirms and list their short titles. If MCP
access failed, state the exact class of failure without exposing credentials.
