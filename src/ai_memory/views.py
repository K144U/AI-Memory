"""Scope-filtered bootstrap packet and derived owner SUMMARY.md generation."""

from __future__ import annotations

from typing import Any

from .catalog import (
    BOOTSTRAP_VERSION,
    COMPACT_CATALOG_PAGE_LIMIT,
    COMPACT_OPEN_CONTEXT_MAX_BYTES,
    CURRENT_FOCUS_DESC_MAX_CHARS,
    CURRENT_FOCUS_MAX_ITEMS,
    DEFAULT_CATALOG_PAGE_LIMIT,
    DEFAULT_OPEN_CONTEXT_MAX_BYTES,
    _invert_iso_for_desc,
    truncate_unicode,
)
from .catalog_service import _project_accessible, build_startup_catalog
from .config import MemoryConfig
from .frontmatter import parse_markdown
from .ids import local_today_str, utc_now_iso
from .index import MemoryIndex, scope_permitted
from .scopes import AreaRegistry
from .tasks import partition_daily_tasks


def _select_current_focus(
    *,
    index: MemoryIndex,
    allowed_scopes: list[str],
    project_id: str | None,
    limit: int = CURRENT_FOCUS_MAX_ITEMS,
) -> list[dict[str, Any]]:
    """Deterministically select up to `limit` current, non-archived state/decision records within permitted scopes."""
    rows = index.query_catalog_records(
        permitted_scopes=allowed_scopes,
        project_id=project_id,
        kinds=["memory"],
        statuses=["current"],
        include_archived=False,
        limit=100,
    )
    focus_candidates = [
        r for r in rows if r.get("record_type") in ("state", "decision") and not r.get("archived")
    ]
    focus_candidates.sort(
        key=lambda r: (
            0 if r.get("record_type") == "state" else 1,
            _invert_iso_for_desc(str(r.get("updated_at") or "")),
            str(r.get("id") or ""),
        )
    )
    out: list[dict[str, Any]] = []
    for r in focus_candidates[:limit]:
        desc, _ = truncate_unicode(str(r.get("short_description") or ""), CURRENT_FOCUS_DESC_MAX_CHARS)
        out.append(
            {
                "id": r["id"],
                "type": r["record_type"],
                "title": r["title"],
                "scope_id": r["scope_id"],
                "status": r["status"],
                "revision": r["revision"],
                "short_description": desc,
            }
        )
    return out


def build_bootstrap_packet(
    *,
    config: MemoryConfig,
    index: MemoryIndex,
    allowed_scopes: list[str],
    project_id: str | None = None,
    areas_registry: AreaRegistry | None = None,
    ctx: dict[str, Any] | None = None,
    detail_level: str = "compact",
    catalog_limit: int | None = None,
    include_note_catalog: bool = False,
    include_archived: bool = False,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """
    Assemble a compact or expanded, strictly scope-filtered bootstrap packet + catalog from permitted source records.
    Uses scope-first indexed SQL queries without materializing all full bodies or reading mixed owner summaries.
    """
    is_compact = detail_level == "compact"
    eff_catalog_limit = (
        catalog_limit
        if catalog_limit is not None
        else (COMPACT_CATALOG_PAGE_LIMIT if is_compact else DEFAULT_CATALOG_PAGE_LIMIT)
    )
    eff_max_bytes = (
        max_bytes
        if max_bytes is not None
        else (COMPACT_OPEN_CONTEXT_MAX_BYTES if is_compact else DEFAULT_OPEN_CONTEXT_MAX_BYTES)
    )

    today = local_today_str(config.timezone)
    project_ok = _project_accessible(index, project_id, allowed_scopes)

    if project_ok:
        current_focus = _select_current_focus(
            index=index,
            allowed_scopes=allowed_scopes,
            project_id=project_id,
            limit=CURRENT_FOCUS_MAX_ITEMS,
        )
        project_memories = (
            []
            if is_compact
            else index.query_catalog_records(
                permitted_scopes=allowed_scopes,
                project_id=project_id,
                kinds=["memory"],
                include_archived=False,
                limit=15,
            )
        )
        open_tasks = index.query_catalog_records(
            permitted_scopes=allowed_scopes,
            project_id=project_id,
            kinds=["task"],
            statuses=["inbox", "next", "in_progress", "blocked"],
            include_archived=False,
            limit=50,
        )
        permitted_projects = index.query_catalog_records(
            permitted_scopes=allowed_scopes,
            kinds=["project"],
            include_archived=False,
            limit=3 if is_compact else 10,
        )
        if project_id:
            permitted_projects = [p for p in permitted_projects if p["id"] == project_id]
    else:
        current_focus = []
        project_memories = []
        open_tasks = []
        permitted_projects = []

    daily = partition_daily_tasks(open_tasks, today)
    task_bucket_cap = 3 if is_compact else 10
    project_cap = 3 if is_compact else 10

    profile_excerpt: str | None = None
    if not is_compact:
        profile_path = config.vault_dir / "PROFILE.md"
        if profile_path.is_file():
            raw_profile = profile_path.read_text(encoding="utf-8")
            try:
                p_meta, _ = parse_markdown(raw_profile)
                # Default to 'personal' if scope_id is absent/malformed so private profiles never leak
                p_scope = str(p_meta.get("scope_id") or "personal").strip().lower()
            except Exception:
                p_scope = "personal"
            if p_scope and scope_permitted(p_scope, allowed_scopes):
                profile_excerpt = raw_profile[:1200]

    if is_compact:
        introduction = "Search with answer_memory/search_memory/catalog_page before reading full records or documents."
        retrieval_workflow = [
            "Use answer_memory for cited answers; use search_memory or catalog_page for discovery.",
            "Read full bodies only for selected IDs via read_page, read_records, or read_document.",
            "Do not recursively call vault_list for routine discovery.",
            "Report gaps clearly when no permitted record matches.",
        ]
        mandatory_workflow = [
            "Before writes, call start_session + append_events verbatim (speaker='user'); cite evt_* in sources.",
            "Use type='state' for temporary activity; assistant suggestions use create_task(origin='assistant_proposal', status='inbox').",
            "Pass unique idempotency_key on writes and call end_session before finishing. Full rules: System/Rules/*.",
        ]
    else:
        introduction = (
            "Portable AI Memory Service. Follow retrieval_workflow and mandatory_workflow below; "
            "full versioned references are readable via read_page."
        )
        retrieval_workflow = [
            "1. Call open_context once at the start of the task and inspect its compact catalog.",
            "2. Use answer_memory, catalog_page (cursor/filters/query), or search_memory for targeted discovery.",
            "3. Read full bodies only for selected relevant IDs via read_page, read_records, or read_document.",
            "4. Do not recursively call vault_list for routine context discovery.",
            "5. Report when no matching record exists; an empty profile does not mean the vault is empty.",
        ]
        mandatory_workflow = [
            "1. Before writing any memory or task, call start_session and append_events with the FULL accessible user message verbatim (use speaker='user', never drop clauses).",
            "2. Persist EVERY distinct item citing the captured evt_* ID in sources=[{'record_id': 'evt_...', 'quote': '...'}]:",
            "   - Temporary experiment or short-term activity -> create_memory(type='state', origin='explicit_user_statement'); never promote to a lasting preference.",
            "   - Actionable task or reminder -> create_task(origin='explicit_user_statement', status='next').",
            "   - Assistant suggestion -> proposal only (create_task with origin='assistant_proposal', proposal=true, status='inbox'); never mark as an accepted current decision.",
            "3. Always call end_session(session_id=...) before finishing a capture/write turn so consolidation runs.",
        ]

    packet: dict[str, Any] = {
        "bootstrap_version": BOOTSTRAP_VERSION,
        "bootstrap_mode": detail_level,
        "introduction": introduction,
        "retrieval_workflow": retrieval_workflow,
        "mandatory_workflow": mandatory_workflow,
        "inline_rules": {
            "event_speakers": ["user", "assistant", "system", "tool", "external"],
            "memory_types": ["fact", "preference", "decision", "state", "lesson", "summary"],
            "memory_origins": ["explicit_user_statement", "observation", "inference", "import"],
            "task_origins": ["explicit_user_statement", "observation", "inference", "import", "assistant_proposal"],
            "idempotency_key_required": True,
            "sources_format": [{"record_id": "evt_...", "quote": "optional verbatim substring"}],
        },
        "timezone": config.timezone,
        "local_date": today,
        "allowed_scopes": allowed_scopes,
        "profile_excerpt": profile_excerpt,
        "current_focus": current_focus,
        "active_projects": [
            {"id": p["id"], "title": p["title"], "scope_id": p["scope_id"], "status": p["status"]}
            for p in permitted_projects[:project_cap]
        ],
        "recent_memories": [
            {
                "id": m["id"],
                "type": m["record_type"],
                "title": m["title"],
                "scope_id": m["scope_id"],
                "status": m["status"],
                "revision": m["revision"],
            }
            for m in project_memories[:15]
        ],
        "daily_tasks": {
            section: [
                {
                    "id": t["id"],
                    "title": t["title"],
                    "scope_id": t["scope_id"],
                    "status": t["status"],
                    "priority": t["metadata"].get("priority", "normal"),
                    "due_date": t["metadata"].get("due_date"),
                    "scheduled_date": t["metadata"].get("scheduled_date"),
                }
                for t in items[:task_bucket_cap]
            ]
            for section, items in daily.items()
        },
        "navigation": [
            "START-HERE.md",
            "System/Rules/READ.md",
            "System/Rules/CREATE.md",
            "System/Rules/UPDATE.md",
            "System/Rules/DELETE.md",
            "System/Rules/MEMORY.md",
            "System/Rules/TASKS.md",
        ],
    }

    if ctx is not None:
        build_startup_catalog(
            config=config,
            index=index,
            areas_registry=areas_registry or AreaRegistry(config),
            ctx=ctx,
            allowed_scopes=allowed_scopes,
            project_id=project_id,
            detail_level=detail_level,
            catalog_limit=eff_catalog_limit,
            include_note_catalog=include_note_catalog,
            include_archived=include_archived,
            max_bytes=eff_max_bytes,
            outer_bootstrap=packet,
        )

    return packet


def render_owner_summary_markdown(index: MemoryIndex) -> str:
    """Generate root SUMMARY.md for the owner from current non-archived records."""
    memories = index.list_records(kind="memory", include_archived=False)
    tasks = index.list_records(kind="task", include_archived=False)
    projects = index.list_records(kind="project", include_archived=False)

    open_tasks = [t for t in tasks if t["status"] not in ("done", "cancelled")]
    source_revs = [{"id": r["id"], "revision": r["revision"]} for r in (projects + memories)[:50]]

    lines = [
        "---",
        'schema_version: "1.0"',
        "type: generated_view",
        f'generated_at: "{utc_now_iso()}"',
        f"active_projects: {len(projects)}",
        f"active_memories: {len(memories)}",
        f"open_tasks: {len(open_tasks)}",
        f"covered_sources_count: {len(source_revs)}",
        "---",
        "# Memory Summary",
        "",
        "> Derived owner overview generated from authoritative records. Restricted clients receive scope-filtered packets instead of this file.",
        "",
        "## Active Projects",
    ]
    if not projects:
        lines.append("_None recorded._")
    else:
        for p in projects[:20]:
            lines.append(f"- **{p['title']}** (`{p['id']}`, scope `{p['scope_id']}`, status `{p['status']}`)")

    lines.extend(["", "## Recent Current Memories"])
    current_memories = [m for m in memories if m["status"] in ("current", "disputed", "uncertain")]
    if not current_memories:
        lines.append("_None recorded._")
    else:
        for m in current_memories[:25]:
            lines.append(
                f"- **{m['title']}** (`{m['id']}`, {m['record_type']}/{m['status']}, rev {m['revision']}, scope `{m['scope_id']}`)"
            )

    lines.extend(["", "## Open Tasks Overview"])
    lines.append(f"- Open tasks: **{len(open_tasks)}** (see [[TODAY]] and area `TASKS.md` views)")
    lines.append("")
    return "\n".join(lines)
