"""FastMCP server exposing KnowledgeForge to Claude Code."""
import os
import json
import logging
import sys
import threading
from functools import partial, wraps

import anyio
from mcp.server.fastmcp import FastMCP

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.core.engine import KnowledgeForgeEngine
from knowledgeforge.core.models import MemoryCard, SearchKnowledgeResponse
from knowledgeforge.interfaces.mcp_api_client import MCP_API_CONCURRENCY, KnowledgeForgeAPIClient

logger = logging.getLogger(__name__)

# Create MCP server
mcp = FastMCP("KnowledgeForge")

# Backend and dispatch state shared by all sessions in this process.
_engine = None
_surface = "mcp-stdio"
_backend_lock = threading.Lock()
_engine_tool_lock = threading.Lock()
_tool_workers = anyio.CapacityLimiter(MCP_API_CONCURRENCY)


def get_engine() -> KnowledgeForgeEngine | KnowledgeForgeAPIClient:
    global _engine
    with _backend_lock:
        if _engine is None:
            backend = os.getenv("KNOWLEDGEFORGE_MCP_BACKEND", "api").strip().lower()
            if backend == "engine":
                _engine = KnowledgeForgeEngine(KnowledgeForgeConfig.load_config())
            elif backend == "api":
                url = os.getenv("KNOWLEDGEFORGE_API_URL", "http://127.0.0.1:8742")
                _engine = KnowledgeForgeAPIClient(url)
            else:
                raise ValueError(f"Unsupported KnowledgeForge MCP backend: {backend}")
        return _engine


def _run_tool(tool, kwargs):
    if isinstance(get_engine(), KnowledgeForgeEngine):
        with _engine_tool_lock:
            return tool(**kwargs)
    return tool(**kwargs)


def _mcp_tool(tool):
    """Register an async dispatcher while keeping the tool's public signature."""
    @wraps(tool)
    async def dispatch(**kwargs):
        return await anyio.to_thread.run_sync(partial(_run_tool, tool, kwargs), limiter=_tool_workers)

    mcp.tool()(dispatch)
    return tool


def _fit_search_payload(
    payload: SearchKnowledgeResponse, limit: int = 14_000, *, code_collection: str = "codebase",
) -> SearchKnowledgeResponse:
    """Budget the formatted MCP text, trimming code before stored notes."""
    def size():
        return len(payload.model_dump_json(indent=2))

    if size() <= limit:
        return payload
    for trim_code in (True, False):
        group = [hit for hit in reversed(payload.results)
                 if (hit.collection == code_collection) == trim_code]
        for hit in group:
            while hit.text_preview and (excess := size() - limit) > 0:
                hit.text_preview = hit.text_preview[:max(0, len(hit.text_preview) - excess)]
                hit.truncated = True
        for hit in group:
            if size() <= limit:
                return payload
            payload.results.remove(hit)
    return payload


@_mcp_tool
def search_knowledge(
    query: str,
    project: str = "",
    collections: str = "",
    tags: str = "",
    language: str = "",
    max_results: int = 6,
    min_score_threshold: float = 0.35,
    n_results: int = 0,
) -> SearchKnowledgeResponse:
    """Search curated memory cards, agent discoveries, facts, runbooks,
    project overviews, and source code from configured projects. Documents
    are currently excluded.

    Returns up to `max_results` stored notes, followed by up to two source-code matches; name `collections` to search code only.

    Pass project when you know which system the question concerns. An
    unknown project returns an empty result list with nearby project names.

    High confidence reflects strong cosine and term evidence. Medium
    reflects adequate term coverage or a qualifying cosine with an informative
    term match. Low reflects limited evidence. Low with no results means the search completed
    without finding relevant stored content. Similarity and matched_terms
    show the evidence. Score orders the results. When truncated is true,
    open ref with get_knowledge_context for the complete note or range.

    Args:
        query: Search text.
        project: Optional project name.
        collections: Comma-separated memory_cards, discoveries, facts,
            runbooks, project_overviews, codebase, or conversations.
            Omit for the default collections, which exclude conversations.
        tags: Optional comma-separated tags.
        language: Optional code language.
        max_results: Maximum result count (default 6).
        min_score_threshold: Minimum rank-fusion score (default 0.35).
        n_results: Alias for max_results.
    """
    engine = get_engine()
    if n_results > 0:
        max_results = n_results

    # Parse comma-separated inputs
    col_list = [c.strip() for c in collections.split(",") if c.strip()] or None
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] or None

    payload = engine.search_knowledge(
        query=query,
        project=project or None,
        max_results=max_results,
        min_score_threshold=min_score_threshold,
        collections=col_list,
        tags=tag_list,
        language=language or None,
        surface=_surface,
    )
    return _fit_search_payload(payload, code_collection=getattr(
        getattr(engine, "config", None), "code_collection", "codebase",
    ))


@_mcp_tool
def get_knowledge_context(file_path: str, start_line: int = 1, line_count: int = 80) -> dict:
    """Open a search result's ref or a local file path.

    Note references return the complete note and ignore the line arguments.

    Args:
        file_path: The ref returned by search_knowledge, or a local file path.
        start_line: Starting line for a plain path (default 1).
        line_count: Number of lines for a plain path (default 80).
    """
    engine = get_engine()
    return engine.get_knowledge_context(file_path, start_line, line_count, surface=_surface)


@_mcp_tool
def store_discovery(
    content: str,
    context: str = "",
    project: str = "",
    category: str = "gotcha",
    severity: str = "important",
    related_files: str = ""
) -> str:
    """Store a discovery or insight found during a programming or debugging session.
    Use this when you find something non-obvious: undocumented behavior, surprising gotchas,
    configuration dependencies, performance insights, or useful patterns.

    Args:
        content: The discovery content - what you found
        context: What you were working on when you found it
        project: Project name this discovery relates to
        category: Category: bugfix|gotcha|performance|config|pattern|dependency|workaround|security
        severity: Severity: critical|important|nice-to-know
        related_files: Comma-separated file paths related to this discovery
    """
    engine = get_engine()
    files = [f.strip() for f in related_files.split(",") if f.strip()]

    discovery = engine.store_discovery(
        content=content,
        context=context,
        project=project,
        category=category,
        severity=severity,
        source_agent="claude-code",
        related_files=files
    )

    return f"Discovery stored (ID: {discovery.discovery_id[:8]}...)\nCategory: {discovery.category}\nSeverity: {discovery.severity}"


@_mcp_tool
def search_semantic_memory(
    query: str,
    record_type: str = "",
    project: str = "",
    max_results: int = 6,
    min_score_threshold: float = 0.35,
) -> str:
    """Search curated semantic memory only: facts, runbooks, and project overviews.

    Args:
        query: Search query text
        record_type: Optional: fact | runbook | project_overview
        project: Optional project filter
        max_results: Max number of results
        min_score_threshold: Minimum score threshold
    """
    engine = get_engine()
    response = engine.search_semantic_records(
        query=query,
        record_type=record_type or None,
        project=project or None,
        max_results=max_results,
        min_score_threshold=min_score_threshold,
        surface=_surface,
    )

    if not response.results:
        return response.note or "No semantic memory results found."

    lines = [f"Found {response.total_results} semantic results ({response.search_time_ms}ms):\n"]
    if response.note:
        lines.insert(0, response.note)
    for i, r in enumerate(response.results, 1):
        meta = r.metadata or {}
        lines.append(f"--- Result {i} (score: {r.score}) ---")
        lines.append(f"Type: {meta.get('record_type', '?')} | Project: {meta.get('project', '-') or '-'} | Trust: {meta.get('trust_level', '?')} | Status: {meta.get('status', '?')}")
        title = meta.get('title', '')
        if title:
            lines.append(f"Title: {title}")
        lines.append(r.content[:500])
        lines.append("")

    return "\n".join(lines)


@_mcp_tool
def list_semantic_memory(
    record_type: str = "",
    project: str = "",
    status: str = "active",
    limit: int = 50,
) -> str:
    """List curated semantic memory records.

    Args:
        record_type: Optional: fact | runbook | project_overview
        project: Optional project filter
        status: active | archived | superseded | expired
        limit: Max number of records
    """
    engine = get_engine()
    records = engine.list_semantic_records(
        record_type=record_type or None,
        project=project or None,
        status=status,
        limit=limit,
    )

    if not records:
        return "No semantic memory records found."

    lines = [f"Found {len(records)} semantic memory records:\n"]
    for r in records:
        lines.append(
            f"- {r.record_id[:8]}... | {r.record_type} | {r.title} | project={r.project or '-'} | status={r.status} | trust={r.trust_level} | confidence={r.confidence:.2f}"
        )
    return "\n".join(lines)


@_mcp_tool
def store_memory_card(
    memory_type: str,
    title: str,
    body: str,
    project: str = "unknown",
    why: str = "",
    status: str = "active_unverified",
    confidence: str = "medium",
    tags: str = "",
    source_conversation: str = "",
    source_date: str = "",
    current_truth: bool = False,
    needs_repo_confirmation: bool = True,
) -> str:
    """Store an atomic structured memory card.

    Use this for durable decisions, constraints, failed attempts, resolutions,
    TODOs, API contracts, and user preferences. Old conversation-derived cards
    should usually be active_unverified or historical, not current truth.
    """
    engine = get_engine()
    card = MemoryCard(
        type=memory_type,
        project=project,
        title=title,
        body=body,
        why=why,
        status=status,
        confidence=confidence,
        source_conversation=source_conversation,
        source_date=source_date,
        current_truth=current_truth,
        needs_repo_confirmation=needs_repo_confirmation,
        tags=[t.strip() for t in tags.split(",") if t.strip()],
    )
    stored = engine.store_memory_card(card)
    return (
        f"Memory card stored: {stored.card_id}\n"
        f"Type: {stored.type}\n"
        f"Project: {stored.project}\n"
        f"Status: {stored.status}\n"
        f"Current truth: {stored.current_truth}"
    )


@_mcp_tool
def search_memory_cards(
    query: str,
    project: str = "",
    memory_type: str = "",
    max_results: int = 8,
    min_score_threshold: float = 0.25,
) -> str:
    """Search extracted structured memory cards only.

    Results include status and current_truth so agents can avoid implementing
    from historical memory alone.
    """
    engine = get_engine()
    response = engine.search_memory_cards(
        query=query,
        project=project or None,
        memory_type=memory_type or None,
        max_results=max_results,
        min_score_threshold=min_score_threshold,
        surface=_surface,
    )
    if not response.results:
        return response.note or "No structured memory card results found."

    lines = [f"Found {response.total_results} memory results ({response.search_time_ms}ms):\n"]
    if response.note:
        lines.insert(0, response.note)
    for i, result in enumerate(response.results, 1):
        meta = result.metadata or {}
        lines.append(f"--- Result {i} (score: {result.score}) ---")
        lines.append(
            " | ".join(
                [
                    f"ID: {meta.get('card_id') or meta.get('memory_card_id') or '?'}",
                    f"Type: {meta.get('type', '?')}",
                    f"Project: {meta.get('project', '-') or '-'}",
                    f"Status: {meta.get('status', '?')}",
                    f"Current truth: {meta.get('current_truth', False)}",
                    f"Confidence: {meta.get('confidence_label', '?')}",
                ]
            )
        )
        title = meta.get("title", "")
        if title:
            lines.append(f"Title: {title}")
        lines.append(KnowledgeForgeEngine.memory_card_body(result.content, meta)[:2000])
        lines.append("")
    return "\n".join(lines)


@_mcp_tool
def list_memory_cards(
    project: str = "",
    memory_type: str = "",
    status: str = "",
    current_truth_only: bool = False,
    limit: int = 50,
) -> str:
    """List structured memory cards with lifecycle metadata."""
    engine = get_engine()
    cards = engine.list_memory_cards(
        project=project or None,
        memory_type=memory_type or None,
        status=status or None,
        current_truth=True if current_truth_only else None,
        limit=limit,
    )
    if not cards:
        return "No structured memory cards found."

    lines = [f"Found {len(cards)} memory cards:\n"]
    for card in cards:
        lines.append(
            f"- {card.card_id[:12]}... | {card.type} | {card.project} | "
            f"status={card.status} | truth={card.current_truth} | "
            f"confidence={card.confidence} | {card.title}"
        )
    return "\n".join(lines)


@_mcp_tool
def answer_memory_cards(
    question: str,
    project: str = "",
    memory_type: str = "",
    status: str = "",
    current_truth_only: bool = False,
    max_cards: int = 5,
    scan_limit: int = 0,
    use_model: bool = True,
) -> dict:
    """Review all matching memory cards and synthesize findings.

    This is the deep-memory path for agents that only want a few returned
    cards but still need the system to consider the wider matching set.

    Returns a structured object with:
    - answer: synthesized answer text
    - findings: cited claims with supporting/conflicting card IDs
    - selected_cards: up to max_cards full memory-card objects with scores
    - considered_count: how many matching cards were reviewed
    - scan_limit_reached: whether more cards may exist beyond scan_limit

    Args:
        question: The question to answer from memory cards
        project: Optional project filter, case-insensitive
        memory_type: Optional memory card type filter
        status: Optional lifecycle status filter
        current_truth_only: Only consider cards marked current_truth
        max_cards: Number of full cards to return, capped internally
        scan_limit: Max matching cards to review before limiting, 0 uses config
        use_model: If false, use deterministic fallback without model cost
    """
    engine = get_engine()
    response = engine.answer_memory_cards(
        question=question,
        project=project or None,
        memory_type=memory_type or None,
        status=status or None,
        current_truth=True if current_truth_only else None,
        max_cards=max_cards,
        scan_limit=scan_limit or None,
        use_model=use_model,
    )
    return response.model_dump()


@_mcp_tool
def get_memory_card_audit() -> str:
    """Show structured memory card counts by status/type/project."""
    engine = get_engine()
    audit = engine.get_memory_audit()
    lines = ["Structured Memory Audit:\n"]
    lines.append(f"- Total cards: {audit['total_cards']}")
    lines.append(f"- Current truth cards: {audit['current_truth_cards']}")
    lines.append(f"- Needs repo confirmation: {audit['needs_repo_confirmation']}")
    lines.append("\nBy status:")
    for key, count in audit["by_status"].items():
        lines.append(f"- {key}: {count}")
    lines.append("\nBy type:")
    for key, count in audit["by_type"].items():
        lines.append(f"- {key}: {count}")
    lines.append("\nBy project:")
    for key, count in audit["by_project"].items():
        lines.append(f"- {key}: {count}")
    return "\n".join(lines)


@_mcp_tool
def get_semantic_audit() -> str:
    """Show lifecycle, linkback, stale-review, and coverage audit data for semantic memory.
    Includes actionable recommendations for each issue found."""
    engine = get_engine()
    audit = engine.get_semantic_audit()
    summary = audit["summary"]

    lines = ["Semantic Memory Audit:\n"]
    lines.append(f"- Active records: {summary['active_records']}")
    lines.append(f"- Archived records: {summary['archived_records']}")
    lines.append(f"- Superseded records: {summary['superseded_records']}")
    lines.append(f"- Records with discovery linkback: {summary['records_with_discovery_linkback']}")
    lines.append(f"- Discoveries with semantic linkback: {summary['discoveries_with_semantic_linkback']}")
    lines.append(f"- Records missing reviewed_at: {summary['records_missing_reviewed_at']}")
    lines.append(f"- Confirmed discoveries not promoted: {summary['confirmed_discoveries_not_promoted']}")
    lines.append(f"- Coverage gap projects: {summary['coverage_gap_projects']}")
    lines.append(f"- Superseded without replacement: {summary['superseded_without_replacement']}")
    lines.append("\nBy type:")
    for k, v in audit["by_type"].items():
        lines.append(f"- {k}: {v}")
    lines.append("\nBy project:")
    for k, v in audit["by_project"].items():
        lines.append(f"- {k}: {v}")

    # Actionable recommendations
    actions = []
    if audit.get("coverage_gap_projects"):
        lines.append("\nCoverage gap projects (indexed code but no semantic records):")
        for p in audit["coverage_gap_projects"]:
            lines.append(f"- {p}")
            actions.append(f"Bootstrap coverage: knowledgeforge semantic bootstrap-project \"{p}\"")
    if audit.get("promotion_candidates"):
        lines.append(f"\nPromotion candidates ({len(audit['promotion_candidates'])} confirmed discoveries not yet promoted):")
        for d in audit["promotion_candidates"][:10]:
            lines.append(f"- {d['discovery_id'][:8]}... | {d['project'] or '-'} | {d['category']} | {d['severity']} | {d['content_preview']}")
        actions.append("View promote commands: knowledgeforge semantic suggest-promotions --commands")
    if audit.get("stale_candidates"):
        lines.append(f"\nStale review candidates ({len(audit['stale_candidates'])} never reviewed):")
        for r in audit["stale_candidates"][:10]:
            age = r.get("age_days", "?")
            lines.append(f"- {r['record_id'][:8]}... | {r['record_type']} | {r['project'] or '-'} | {r['title']} | age: {age}d")
        actions.append("Review stale records: knowledgeforge semantic review-stale --commands")

    if actions:
        lines.append("\n--- Recommended Actions ---")
        for a in actions:
            lines.append(f"  {a}")

    return "\n".join(lines)


@_mcp_tool
def suggest_semantic_promotions(project: str = "", limit: int = 20) -> str:
    """Suggest confirmed discoveries that should likely be promoted into semantic memory.
    Includes copy-paste CLI commands for each suggestion."""
    engine = get_engine()
    suggestions = engine.suggest_promotions(project=project or None, limit=limit)
    if not suggestions:
        return "No promotion suggestions found."
    lines = [f"Found {len(suggestions)} promotion suggestions:\n"]
    for s in suggestions:
        lines.append(f"- {s['discovery_id'][:8]}... | project={s['project'] or '-'} | category={s['category']} | severity={s['severity']} | suggested={s['suggested_record_type']} | {s['title']}")
        lines.append(f"  Command: {s['promote_command']}")
    return "\n".join(lines)


@_mcp_tool
def generate_project_overview(project: str) -> str:
    """Generate and store a first-pass semantic project overview."""
    engine = get_engine()
    record = engine.generate_project_overview(project, surface=_surface)
    return f"Generated project overview: {record.title} (ID: {record.record_id})"


@_mcp_tool
def bootstrap_project_semantic_coverage(project: str) -> str:
    """Bootstrap semantic coverage for a project with an overview and promotion suggestions."""
    engine = get_engine()
    result = engine.bootstrap_project_semantic_coverage(project, surface=_surface)
    lines = [f"Bootstrapped semantic coverage for {project}:"]
    lines.append(f"- Overview record: {result['overview_title']} ({result['overview_record_id']})")
    lines.append(f"- Suggested promotions: {len(result['suggested_promotions'])}")
    for s in result['suggested_promotions'][:10]:
        lines.append(f"  - {s['discovery_id'][:8]}... | {s['suggested_record_type']} | {s['title']}")
    return "\n".join(lines)


@_mcp_tool
def get_project_context(project: str) -> str:
    """Get code, memory and recent discovery context for a project."""
    return get_engine().get_project_context(project, surface=_surface)

@_mcp_tool
def list_projects() -> str:
    """List all indexed projects with their stats."""
    engine = get_engine()
    projects = engine.list_projects()

    if not projects:
        return "No projects indexed yet."

    lines = ["Indexed Projects:\n"]
    for p in projects:
        lines.append(f"- {p.name} ({p.type}): {p.total_chunks} chunks, {p.file_count} files")
        lines.append(f"  Path: {p.path}")

    return "\n".join(lines)


@_mcp_tool
def ingest_path(path: str, project_name: str = "") -> str:
    """Trigger ingestion of a file or directory into the knowledge base.

    For directories: recursively walks all files, ingesting both markdown (.md)
    files into the documents collection and code files into the codebase collection.
    For single files: auto-detects collection based on file extension.

    Args:
        path: Path to file or directory to ingest
        project_name: Project name (used for code files; auto-detected from dirname if empty)
    """
    engine = get_engine()

    import os
    if os.path.isdir(path):
        name = project_name or os.path.basename(path)
        result = engine.ingest_project(path, name)
    else:
        result = engine.ingest_file(path)

    errors_str = f"\nErrors: {'; '.join(result.errors)}" if result.errors else ""
    return (f"Ingestion complete: {result.files_processed} files processed, "
            f"{result.files_skipped} skipped, {result.chunks_created} chunks created "
            f"({result.duration_seconds}s){errors_str}")


@_mcp_tool
def get_discoveries(
    project: str = "",
    unconfirmed_only: bool = False,
    category: str = ""
) -> str:
    """Retrieve discoveries from past debugging and programming sessions.

    Args:
        project: Filter by project name
        unconfirmed_only: Only show unconfirmed discoveries
        category: Filter by category (bugfix|gotcha|performance|config|pattern|dependency|workaround|security)
    """
    engine = get_engine()
    discoveries = engine.get_discoveries(
        project=project or None,
        unconfirmed_only=unconfirmed_only,
        category=category or None
    )

    if not discoveries:
        return "No discoveries found."

    lines = [f"Found {len(discoveries)} discoveries:\n"]
    for d in discoveries:
        status = "Confirmed" if d.confirmed else "Unconfirmed"
        lines.append(f"ID: {d.discovery_id[:8]}... | {d.category} | {d.severity} | {status}")
        lines.append(f"  {d.content[:200]}")
        if d.context:
            lines.append(f"  Context: {d.context[:100]}")
        lines.append("")

    return "\n".join(lines)


@_mcp_tool
def search_conversations(
    query: str,
    project: str = "",
    source_agent: str = "",
    after: str = "",
    before: str = "",
    n_results: int = 10
) -> str:
    """Search past conversations semantically. Finds relevant exchanges from
    Claude Code, Codex, and Gemini conversation history.

    Args:
        query: Search query text
        project: Filter by project name (optional)
        source_agent: Filter by agent: claude, codex, or gemini (optional)
        after: Only include results after this date, YYYY-MM-DD (optional)
        before: Only include results before this date, YYYY-MM-DD (optional)
        n_results: Number of results to return (default: 10)
    """
    engine = get_engine()

    response = engine.search_conversations(
        query=query,
        project=project or None,
        source_agent=source_agent or None,
        after=after or None,
        before=before or None,
        n_results=n_results,
        surface=_surface,
    )

    if not response.results:
        return response.note or "No matching conversations found."

    lines = [f"Found {response.total_results} results ({response.search_time_ms}ms):\n"]
    if response.note:
        lines.insert(0, response.note)
    for i, r in enumerate(response.results, 1):
        meta = r.metadata
        session = meta.get("session_id", "?")[:12]
        ts = meta.get("timestamp", "?")[:10]
        agent = meta.get("source_agent", "?")
        proj = meta.get("project", "?")
        tools = meta.get("tool_names", "")
        category = meta.get("category", "")
        lines.append(f"--- Result {i} (score: {r.score}) ---")
        lines.append(f"Session: {session}... | Date: {ts} | Agent: {agent} | Project: {proj}")
        if category:
            lines.append(f"Category: {category}")
        if tools:
            lines.append(f"Tools: {tools}")
        lines.append(f"{r.content[:600]}")
        lines.append("")

    return "\n".join(lines)


@_mcp_tool
def read_conversation(
    session_id: str,
    start_line: int = 0,
    end_line: int = 0
) -> str:
    """Read a specific conversation by session ID. Returns formatted markdown
    with human messages, assistant responses, and tool usage.

    Args:
        session_id: Session UUID to look up
        start_line: Starting line number, 1-indexed (optional, default: beginning)
        end_line: Ending line number, 1-indexed (optional, default: end of file)
    """
    engine = get_engine()
    return engine.get_conversation(
        session_id=session_id,
        start_line=start_line or None,
        end_line=end_line or None,
    )


@_mcp_tool
def import_ob1_thoughts(
    supabase_url: str,
    supabase_key: str,
    limit: int = 50,
    since: str = "",
    type_filter: str = "",
) -> str:
    """Import thoughts from OB1 (Open Brain) into KnowledgeForge.

    Fetches thoughts from the OB1 Supabase database and indexes them
    in KnowledgeForge's documents collection for unified search.

    Args:
        supabase_url: OB1 Supabase project URL (e.g., https://xxx.supabase.co)
        supabase_key: OB1 Supabase service role key
        limit: Maximum number of thoughts to import (default 50)
        since: Only import thoughts created after this ISO date (optional)
        type_filter: Filter by thought type in metadata (optional)
    """
    result = get_engine().import_ob1_thoughts(
        supabase_url=supabase_url, supabase_key=supabase_key,
        limit=limit, since=since, type_filter=type_filter,
    )
    if result.get("reason") == "documents_disabled":
        return f"Skipped {result['skipped']} OB1 thoughts because KnowledgeForge documents are disabled."
    if not result["imported"]:
        return "No OB1 thoughts found matching criteria."
    return f"Imported {result['imported']} OB1 thoughts into KnowledgeForge documents collection."


@_mcp_tool
def export_discoveries_to_ob1(
    supabase_url: str,
    supabase_key: str,
    project: str = "",
    confirmed_only: bool = True,
) -> str:
    """Export KnowledgeForge discoveries to OB1 as thoughts.

    Pushes confirmed discoveries to OB1's Supabase database.
    Each discovery becomes a thought with source metadata.

    Args:
        supabase_url: OB1 Supabase project URL
        supabase_key: OB1 Supabase service role key
        project: Filter discoveries by project (optional)
        confirmed_only: Only export confirmed discoveries (default true)
    """
    result = get_engine().export_discoveries_to_ob1(
        supabase_url=supabase_url, supabase_key=supabase_key,
        project=project, skip_unconfirmed=confirmed_only,
    )
    return f"Export complete: {result['synced']} synced, {result['skipped']} skipped, {result['failed']} failed."


def main():
    """Run the MCP server."""
    global _surface
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    transport = os.environ.get("KNOWLEDGEFORGE_MCP_TRANSPORT", "stdio").strip().lower()
    network_transports = {"sse", "streamable-http"}

    _surface = "mcp-http" if transport in network_transports else "mcp-stdio"
    if transport in network_transports:
        # The FastMCP settings object is created at import time, so update it directly.
        host = (
            os.environ.get("KNOWLEDGEFORGE_MCP_HOST")
            or os.environ.get("FASTMCP_HOST")
            or "127.0.0.1"  # Bind to localhost; use auth gateway for remote access
        )
        raw_port = (
            os.environ.get("KNOWLEDGEFORGE_MCP_PORT")
            or os.environ.get("FASTMCP_PORT")
            or "8743"
        )
        try:
            port = int(raw_port)
        except ValueError:
            logger.warning("Invalid MCP port '%s', using 8743", raw_port)
            port = 8743

        mcp.settings.host = host
        mcp.settings.port = port
        mcp.settings.json_response = True

        mount_path = os.environ.get("KNOWLEDGEFORGE_MCP_MOUNT_PATH") or None
        mcp.run(transport=transport, mount_path=mount_path)
        return

    if transport != "stdio":
        logger.warning("Unknown transport '%s', falling back to stdio", transport)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
