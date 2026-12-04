# How agents use KnowledgeForge

This is the instruction block for agent instruction files (`CLAUDE.md`, `AGENTS.md` and
equivalents). The copy between the two markers is what gets installed; keep the installed
copies identical to it.

<!-- knowledgeforge:start -->
## KnowledgeForge (required)

KnowledgeForge is the shared memory of this fleet: curated memory cards, agent discoveries,
facts, runbooks and the source code of the indexed projects. Use it at the start of a task,
while you work, and at the end.

### Search at the start of every task

- Call `search_knowledge(query, project)`. Put the specific things in the query: function and
  file names, error text, host names, feature names. Pass `project` when you know which system
  the question is about (the repository or folder name; older spellings resolve automatically).
- Read `confidence` and `note` first. `low` with no results means nothing relevant is stored.
  Rephrase once with more specific identifiers, or drop `project`, then move on. It does not
  mean the search failed.
- Results are stored notes first, followed by up to two source-code matches. `similarity` and
  `matched_terms` are the evidence; `score` only orders the results.
- `truncated: true` means the note is longer than what you were shown. Open it with
  `get_knowledge_context(file_path=<the result's ref>)`.
- For code only, pass `collections="codebase"`. For past sessions, use `search_conversations`.
- Treat a note as a lead. Check its date and status, and verify against the code or the
  running system before you act on it.

### Store while you work and when you finish

- Call `store_discovery(content, context, project, category, severity)` when you learn
  something that is not obvious from the code: a root cause, a gotcha, a decision and its
  reason, a procedure that worked, an approach that failed.
- One finding per note. Make it readable on its own: the date, the exact names (files,
  functions, hosts, commits), and what you verified versus what you assume.
- At the end of a task, store a short outcome note: what changed, what was decided, what is
  left to do.
- Never store secrets, tokens or passwords.

### If KnowledgeForge is unavailable

If the tools are missing or return "KnowledgeForge API is not reachable", say so in your
report and carry on with the task. Do not retry in a loop, do not start your own
KnowledgeForge server, and do not open its data files.
<!-- knowledgeforge:end -->

## Where it is installed

| Agent | Instruction file | Connection |
|---|---|---|
| Claude Code | `~/.claude/CLAUDE.md` | MCP server `knowledgeforge` |
| Codex | `~/.codex/AGENTS.md` | MCP server `knowledgeforge` |
| opencode | `~/.config/opencode/AGENTS.md` | `mcp.knowledgeforge` in `opencode.json` |
| DeepSeek harness | see the harness profile on each machine | MCP server `knowledgeforge` |

On this server agents connect to `http://127.0.0.1:8743/mcp`. Stations on the Tailnet connect
through the gateway with their station credentials; see
[remote-mcp-client-configs.md](remote-mcp-client-configs.md).
