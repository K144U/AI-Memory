"""Scope-first catalog assembly, keyset pagination, query ranking, and budget enforcement."""

from __future__ import annotations

import time
from typing import Any

from .access import ClientIdentity, intersect_scopes
from .catalog import (
    CATALOG_VERSION,
    DEFAULT_CATALOG_PAGE_LIMIT,
    DEFAULT_OPEN_CONTEXT_MAX_BYTES,
    DESCRIPTION_MAX_CHARS,
    EXCERPT_VERSION,
    HARD_OPEN_CONTEXT_MAX_BYTES,
    KEY_CAP_DECISIONS,
    KEY_CAP_PROJECTS,
    KEY_CAP_STATES,
    KEY_CAP_TASKS,
    MAX_CATALOG_PAGE_LIMIT,
    MAX_FILTER_ITEMS,
    MAX_QUERY_CHARS,
    CatalogCounts,
    CatalogDiagnostics,
    CatalogEntry,
    _invert_iso_for_desc,
    baseline_rank_bucket,
    compute_filter_hash,
    compute_scope_hash,
    fit_entries_to_budget,
    score_query_candidate,
    serialized_utf8_bytes,
    task_urgency_sort_key,
    truncate_unicode,
)
from .config import MemoryConfig
from .errors import MemoryServiceError
from .ids import local_today_str, new_id, utc_now, utc_now_iso
from .index import MemoryIndex, scope_permitted
from .scopes import AreaRegistry

VALID_CATALOG_KINDS = frozenset({"memory", "task", "project", "document", "session", "note"})


def _row_to_catalog_entry(
    row: dict[str, Any],
    *,
    relations_map: dict[str, list[dict[str, str]]],
    score: float | None = None,
) -> dict[str, Any]:
    meta = row.get("metadata") or {}
    raw_desc = str(row.get("short_description") or "")
    desc, desc_trunc = truncate_unicode(raw_desc, DESCRIPTION_MAX_CHARS)
    entry = CatalogEntry(
        id=row["id"],
        kind=row["kind"],
        type=row.get("record_type") or row["kind"],
        scope_id=row["scope_id"],
        title=row["title"],
        status=row["status"],
        updated_at=row["updated_at"],
        revision=int(row.get("revision", 1)),
        project_id=row.get("project_id"),
        short_description=desc,
        description_truncated=desc_trunc or raw_desc.endswith("..."),
        tags=list(row.get("tags") or []),
        relations=relations_map.get(row["id"], []),
        folder=row.get("folder"),
        path=row.get("path"),
        due_date=meta.get("due_date") if row["kind"] == "task" else None,
        scheduled_date=meta.get("scheduled_date") if row["kind"] == "task" else None,
        priority=meta.get("priority") if row["kind"] == "task" else None,
        archived=bool(row.get("archived")),
        score=score,
    )
    return entry.to_dict()


def _assert_entries_permitted(entries: list[dict[str, Any]], permitted_scopes: list[str]) -> None:
    """Defense-in-depth invariant (Section 11.2 step 10): never emit out-of-scope entries."""
    for entry in entries:
        if not scope_permitted(str(entry.get("scope_id") or ""), permitted_scopes):
            raise MemoryServiceError("processing_failed", "Scope isolation invariant violated")


def _project_accessible(index: MemoryIndex, project_id: str | None, permitted_scopes: list[str]) -> bool:
    """Section 12.3: verify a requested project_id is itself readable in the active context."""
    if not project_id:
        return True
    rec = index.get_record(project_id)
    if rec is None or rec["kind"] != "project" or rec.get("archived"):
        return False
    return scope_permitted(rec["scope_id"], permitted_scopes)


def _normalize_bm25(rows: list[dict[str, Any]]) -> dict[str, float]:
    """Normalize SQLite FTS5 bm25() values (more negative = better match) into [0, 1]."""
    raw_scores: list[tuple[str, float]] = []
    for r in rows:
        bm = r.get("bm25_score")
        if bm is not None:
            # bm25 in SQLite is negative; invert so larger is better
            raw_scores.append((r["id"], max(0.0, -float(bm))))
    if not raw_scores:
        return {}
    max_val = max(v for _, v in raw_scores)
    if max_val <= 0.0:
        return {rid: 0.5 for rid, _ in raw_scores}
    return {rid: min(1.0, val / max_val) for rid, val in raw_scores}


def _baseline_sort_key(row: dict[str, Any]) -> tuple[int, str, str]:
    return (baseline_rank_bucket(row), _invert_iso_for_desc(row.get("updated_at", "")), row["id"])


def _converge_measured_bytes(measure_target: dict[str, Any], catalog_obj: dict[str, Any]) -> int:
    """Converge budget.serialized_bytes and diagnostics.response_bytes to exact UTF-8 payload length."""
    actual_bytes = serialized_utf8_bytes(measure_target)
    for _ in range(4):
        catalog_obj["budget"]["serialized_bytes"] = actual_bytes
        catalog_obj["diagnostics"]["response_bytes"] = actual_bytes
        new_bytes = serialized_utf8_bytes(measure_target)
        if new_bytes == actual_bytes:
            break
        actual_bytes = new_bytes
    return actual_bytes


def build_startup_catalog(
    *,
    config: MemoryConfig,
    index: MemoryIndex,
    areas_registry: AreaRegistry,
    ctx: dict[str, Any],
    allowed_scopes: list[str],
    project_id: str | None = None,
    detail_level: str = "compact",
    catalog_limit: int = DEFAULT_CATALOG_PAGE_LIMIT,
    include_note_catalog: bool = False,
    include_archived: bool = False,
    max_bytes: int = DEFAULT_OPEN_CONTEXT_MAX_BYTES,
    outer_bootstrap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the compact, scope-filtered startup catalog for `open_context`."""
    t0 = time.perf_counter()
    clamped_limit = max(1, min(int(catalog_limit), MAX_CATALOG_PAGE_LIMIT))
    clamped_max_bytes = max(4_096, min(int(max_bytes), HARD_OPEN_CONTEXT_MAX_BYTES))
    today = local_today_str(config.timezone)

    # Privacy check: unknown or unauthorized project_id returns an empty permitted view without leaking existence
    if not _project_accessible(index, project_id, allowed_scopes):
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        catalog: dict[str, Any] = {
            "version": CATALOG_VERSION,
            "excerpt_version": EXCERPT_VERSION,
            "generated_at": utc_now_iso(),
            "scope_ids": list(allowed_scopes),
            "project_id": project_id,
            "counts": CatalogCounts().to_dict(),
            "areas": [],
            "projects": [],
            "key_records": [],
            "entries": [],
            "page": {"limit": clamped_limit, "next_cursor": None, "has_more": False},
            "budget": {"max_bytes": clamped_max_bytes, "serialized_bytes": 0, "truncated": False},
            "diagnostics": CatalogDiagnostics(
                operation="open_context",
                elapsed_ms=elapsed_ms,
                candidate_count=0,
                permitted_candidate_count=0,
                returned_count=0,
                response_bytes=0,
                truncated=False,
                cursor_present=False,
                detail_level=detail_level,
            ).to_dict(),
        }
        measure_target = outer_bootstrap if outer_bootstrap is not None else catalog
        if outer_bootstrap is not None:
            outer_bootstrap["catalog"] = catalog
        _converge_measured_bytes(measure_target, catalog)
        return catalog

    counts = index.catalog_counts(
        permitted_scopes=allowed_scopes,
        project_id=project_id,
        include_archived=include_archived,
    )
    rec_area_counts, note_area_counts = index.catalog_area_counts(
        permitted_scopes=allowed_scopes,
        project_id=project_id,
        include_archived=include_archived,
    )
    all_areas = areas_registry.list_areas()
    permitted_areas: list[dict[str, Any]] = []
    for slug, cfg in all_areas.items():
        if scope_permitted(slug, allowed_scopes) or any(
            s.startswith(slug + "/") for s in allowed_scopes
        ):
            permitted_areas.append(
                {
                    "scope_id": slug,
                    "folder": cfg.get("folder", slug),
                    "description": cfg.get("description", ""),
                    "record_count": rec_area_counts.get(slug, 0),
                    "note_count": note_area_counts.get(slug, 0),
                }
            )

    # Fetch bounded candidates per category via scope-first SQL (never reads body_text)
    candidate_records = index.query_catalog_records(
        permitted_scopes=allowed_scopes,
        project_id=project_id,
        kinds=["memory", "task", "project", "document"],
        include_archived=include_archived,
        limit=500,
    )
    candidate_notes: list[dict[str, Any]] = []
    if include_note_catalog:
        candidate_notes = index.query_catalog_notes(
            permitted_scopes=allowed_scopes,
            project_id=project_id,
            limit=100,
        )

    all_candidates = candidate_records + candidate_notes
    candidate_count = len(all_candidates)

    # Select key_records ranked by purpose (Section 8.1); use tighter caps in compact mode
    state_cap = 3 if detail_level == "compact" else KEY_CAP_STATES
    decision_cap = 3 if detail_level == "compact" else KEY_CAP_DECISIONS
    task_cap = 5 if detail_level == "compact" else KEY_CAP_TASKS
    project_cap = 3 if detail_level == "compact" else KEY_CAP_PROJECTS

    states = [
        r for r in candidate_records if r["kind"] == "memory" and r["record_type"] == "state" and r["status"] == "current"
    ]
    states.sort(key=lambda r: (_invert_iso_for_desc(r["updated_at"]), r["id"]))
    key_states = states[:state_cap]

    decisions = [
        r for r in candidate_records if r["kind"] == "memory" and r["record_type"] == "decision" and r["status"] == "current"
    ]
    decisions.sort(key=lambda r: (_invert_iso_for_desc(r["updated_at"]), r["id"]))
    key_decisions = decisions[:decision_cap]

    open_tasks = [
        r for r in candidate_records if r["kind"] == "task" and r["status"] not in ("done", "cancelled")
    ]
    open_tasks.sort(key=lambda r: task_urgency_sort_key(r, today))
    key_tasks = open_tasks[:task_cap]

    projects = [r for r in candidate_records if r["kind"] == "project"]
    projects.sort(key=lambda r: (_invert_iso_for_desc(r["updated_at"]), r["id"]))
    key_projects = projects[:project_cap]

    key_rows = key_states + key_decisions + key_tasks + key_projects
    key_ids = {r["id"] for r in key_rows}

    # Remaining inventory entries exclude key_records to prevent duplication (Section 8)
    remaining_rows = [r for r in all_candidates if r["id"] not in key_ids]
    remaining_rows.sort(key=_baseline_sort_key)

    # Batch-fetch permitted relations for key_rows + top remaining slice
    rel_ids = [r["id"] for r in key_rows if r["kind"] != "note"] + [
        r["id"] for r in remaining_rows[: clamped_limit + 5] if r["kind"] != "note"
    ]
    relations_map = index.get_permitted_relations_batch(rel_ids, allowed_scopes)

    key_entries = [_row_to_catalog_entry(r, relations_map=relations_map) for r in key_rows]
    remaining_entries = [
        _row_to_catalog_entry(r, relations_map=relations_map) for r in remaining_rows[: clamped_limit + 1]
    ]

    _assert_entries_permitted(key_entries, allowed_scopes)
    _assert_entries_permitted(remaining_entries, allowed_scopes)

    catalog_obj: dict[str, Any] = {
        "version": CATALOG_VERSION,
        "excerpt_version": EXCERPT_VERSION,
        "generated_at": utc_now_iso(),
        "scope_ids": list(allowed_scopes),
        "project_id": project_id,
        "counts": counts,
        "areas": permitted_areas,
        "projects": [
            {
                "id": p["id"],
                "title": p["title"],
                "scope_id": p["scope_id"],
                "status": p["status"],
                "short_description": p.get("short_description", ""),
            }
            for p in key_projects
        ],
        "key_records": key_entries,
        "entries": [],
        "page": {"limit": clamped_limit, "next_cursor": None, "has_more": False},
        "budget": {"max_bytes": clamped_max_bytes, "serialized_bytes": 0, "truncated": False},
        "diagnostics": {},
    }

    measure_target = outer_bootstrap if outer_bootstrap is not None else catalog_obj
    if outer_bootstrap is not None:
        outer_bootstrap["catalog"] = catalog_obj

    # Fit remaining entries within both clamped_limit and UTF-8 byte budget
    # Reserve 420 bytes for cursor ID + diagnostics + detail_level fields
    effective_budget = max(1_024, clamped_max_bytes - 420)
    truncated_key_records = False
    while catalog_obj["key_records"] and serialized_utf8_bytes(measure_target) > effective_budget:
        catalog_obj["key_records"].pop()
        truncated_key_records = True
    if truncated_key_records:
        key_ids = {e["id"] for e in catalog_obj["key_records"]}
        remaining_rows = [r for r in all_candidates if r["id"] not in key_ids]
        remaining_rows.sort(key=_baseline_sort_key)
        remaining_entries = [
            _row_to_catalog_entry(r, relations_map=relations_map) for r in remaining_rows[: clamped_limit + 1]
        ]

    final_bytes, truncated_by_budget = fit_entries_to_budget(
        base_envelope=measure_target,
        entries=remaining_entries,
        max_bytes=effective_budget,
        max_entries=clamped_limit,
        entries_target=catalog_obj["entries"],
    )
    truncated_by_budget = truncated_by_budget or truncated_key_records

    returned_entries_count = len(catalog_obj["entries"])
    has_more = returned_entries_count < len(remaining_rows)
    next_cursor: str | None = None

    if has_more and returned_entries_count > 0:
        last_row = remaining_rows[returned_entries_count - 1]
        last_key = list(_baseline_sort_key(last_row))
        filter_spec = {
            "project_id": project_id,
            "area": None,
            "kinds": sorted(["memory", "task", "project", "document"] + (["note"] if include_note_catalog else [])),
            "statuses": None,
            "query": "",
            "include_notes": include_note_catalog,
            "include_archived": include_archived,
        }
        cursor_id = new_id("cur")
        index.save_cursor(
            cursor_id=cursor_id,
            version=CATALOG_VERSION,
            context_id=ctx["context_id"],
            client_id=ctx["client_id"],
            scope_hash=compute_scope_hash(allowed_scopes),
            project_id=project_id,
            filter_hash=compute_filter_hash(filter_spec),
            payload={"mode": "baseline", "last_key": last_key, "exclude_ids": sorted(key_ids)},
            issued_at=utc_now_iso(),
            expires_at=ctx["expires_at"],
        )
        next_cursor = cursor_id
    elif has_more and returned_entries_count == 0:
        # Budget was tight enough that 0 remaining entries fit; still issue cursor starting before first remaining row
        filter_spec = {
            "project_id": project_id,
            "area": None,
            "kinds": sorted(["memory", "task", "project", "document"] + (["note"] if include_note_catalog else [])),
            "statuses": None,
            "query": "",
            "include_notes": include_note_catalog,
            "include_archived": include_archived,
        }
        cursor_id = new_id("cur")
        index.save_cursor(
            cursor_id=cursor_id,
            version=CATALOG_VERSION,
            context_id=ctx["context_id"],
            client_id=ctx["client_id"],
            scope_hash=compute_scope_hash(allowed_scopes),
            project_id=project_id,
            filter_hash=compute_filter_hash(filter_spec),
            payload={"mode": "baseline", "last_key": None, "exclude_ids": sorted(key_ids)},
            issued_at=utc_now_iso(),
            expires_at=ctx["expires_at"],
        )
        next_cursor = cursor_id

    catalog_obj["page"] = {
        "limit": clamped_limit,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    diag = CatalogDiagnostics(
        operation="open_context",
        elapsed_ms=elapsed_ms,
        candidate_count=candidate_count,
        permitted_candidate_count=candidate_count,
        returned_count=len(catalog_obj["key_records"]) + returned_entries_count,
        response_bytes=0,
        truncated=truncated_by_budget or has_more,
        cursor_present=next_cursor is not None,
        detail_level=detail_level,
    ).to_dict()
    catalog_obj["diagnostics"] = diag
    catalog_obj["budget"] = {
        "max_bytes": clamped_max_bytes,
        "serialized_bytes": 0,
        "truncated": truncated_by_budget or has_more,
    }
    _converge_measured_bytes(measure_target, catalog_obj)
    return catalog_obj


def build_catalog_page(
    *,
    config: MemoryConfig,
    index: MemoryIndex,
    client: ClientIdentity,
    ctx: dict[str, Any],
    payload: dict[str, Any],
) -> dict[str, Any]:
    """
    Execute `catalog_page`: bounded, scope-first, deterministic paginated discovery and lexical search.
    """
    t0 = time.perf_counter()
    raw_limit = payload.get("limit", DEFAULT_CATALOG_PAGE_LIMIT)
    if not isinstance(raw_limit, int) or isinstance(raw_limit, bool) or raw_limit < 1 or raw_limit > MAX_CATALOG_PAGE_LIMIT:
        raise MemoryServiceError(
            "validation_failed",
            f"limit must be an integer between 1 and {MAX_CATALOG_PAGE_LIMIT}",
        )
    limit = raw_limit

    query = str(payload.get("query") or "").strip()
    if len(query) > MAX_QUERY_CHARS:
        raise MemoryServiceError("validation_failed", f"query exceeds max length ({MAX_QUERY_CHARS})")

    project_id = payload.get("project_id")
    if project_id is not None and (not isinstance(project_id, str) or not project_id.strip()):
        raise MemoryServiceError("validation_failed", "project_id must be a non-empty string when provided")
    project_id = project_id.strip() if isinstance(project_id, str) else None

    area = payload.get("area")
    if area is not None and (not isinstance(area, str) or not area.strip()):
        raise MemoryServiceError("validation_failed", "area must be a non-empty string when provided")
    area = area.strip().lower() if isinstance(area, str) else None

    raw_kinds = payload.get("kinds")
    kinds: list[str] | None = None
    if raw_kinds is not None:
        if not isinstance(raw_kinds, list) or len(raw_kinds) > MAX_FILTER_ITEMS:
            raise MemoryServiceError("validation_failed", "kinds must be a bounded list of strings")
        kinds = sorted(set(str(k).strip().lower() for k in raw_kinds if str(k).strip()))
        invalid = set(kinds) - VALID_CATALOG_KINDS
        if invalid:
            raise MemoryServiceError("validation_failed", f"Unsupported catalog kinds: {sorted(invalid)}")

    raw_statuses = payload.get("statuses")
    statuses: list[str] | None = None
    if raw_statuses is not None:
        if not isinstance(raw_statuses, list) or len(raw_statuses) > MAX_FILTER_ITEMS:
            raise MemoryServiceError("validation_failed", "statuses must be a bounded list of strings")
        statuses = sorted(set(str(s).strip().lower() for s in raw_statuses if str(s).strip()))

    include_archived = bool(payload.get("include_archived", False))
    include_notes = bool(payload.get("include_notes", kinds is not None and "note" in kinds))
    max_bytes = int(payload.get("max_bytes", DEFAULT_OPEN_CONTEXT_MAX_BYTES))
    max_bytes = max(4_096, min(max_bytes, HARD_OPEN_CONTEXT_MAX_BYTES))

    # Effective scopes: always re-derived from active context (already intersected with current credential)
    effective_scopes = (
        intersect_scopes(ctx["allowed_scopes"], [area]) if area else list(ctx["allowed_scopes"])
    )

    default_kinds = sorted(["memory", "task", "project", "document"] + (["note"] if include_notes else []))
    effective_kinds = kinds if kinds is not None else default_kinds

    filter_spec = {
        "project_id": project_id,
        "area": area,
        "kinds": effective_kinds,
        "statuses": statuses,
        "query": query,
        "include_notes": include_notes or ("note" in effective_kinds),
        "include_archived": include_archived,
    }
    scope_hash = compute_scope_hash(effective_scopes)
    filter_hash = compute_filter_hash(filter_spec)

    # Validate continuation cursor if provided (Section 9 & 12.4)
    cursor_token = payload.get("cursor")
    cursor_last_key: list[Any] | None = None
    cursor_exclude_ids: set[str] = set()
    if cursor_token is not None:
        if not isinstance(cursor_token, str) or not cursor_token.strip():
            raise MemoryServiceError("validation_failed", "cursor must be a non-empty string")
        cur_row = index.get_cursor(cursor_token.strip())
        if cur_row is None:
            raise MemoryServiceError("validation_failed", "Invalid or expired catalog cursor")
        if (
            int(cur_row["version"]) != CATALOG_VERSION
            or cur_row["context_id"] != ctx["context_id"]
            or cur_row["client_id"] != client.client_id
            or cur_row["scope_hash"] != scope_hash
            or cur_row["project_id"] != project_id
            or cur_row["filter_hash"] != filter_hash
            or cur_row["expires_at"] <= utc_now_iso()
        ):
            raise MemoryServiceError(
                "validation_failed",
                "Catalog cursor is expired, mismatched, or bound to a different context/scope/filter",
            )
        cur_payload = cur_row["payload"]
        cursor_last_key = cur_payload.get("last_key")
        cursor_exclude_ids = set(cur_payload.get("exclude_ids") or [])

    # Empty scopes or unauthorized project_id -> empty permitted result (no leak)
    if not effective_scopes or not _project_accessible(index, project_id, effective_scopes):
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        resp: dict[str, Any] = {
            "version": CATALOG_VERSION,
            "scope_ids": effective_scopes,
            "project_id": project_id,
            "counts": CatalogCounts().to_dict(),
            "entries": [],
            "page": {"limit": limit, "next_cursor": None, "has_more": False},
            "budget": {"max_bytes": max_bytes, "serialized_bytes": 0, "truncated": False},
            "diagnostics": CatalogDiagnostics(
                operation="catalog_page",
                elapsed_ms=elapsed_ms,
                candidate_count=0,
                permitted_candidate_count=0,
                returned_count=0,
                response_bytes=0,
                truncated=False,
                cursor_present=False,
            ).to_dict(),
        }
        b = serialized_utf8_bytes(resp)
        resp["budget"]["serialized_bytes"] = b
        resp["diagnostics"]["response_bytes"] = b
        return resp

    counts = index.catalog_counts(
        permitted_scopes=effective_scopes,
        project_id=project_id,
        include_archived=include_archived,
    )

    rec_kinds = [k for k in effective_kinds if k != "note"]
    want_notes = "note" in effective_kinds or include_notes

    rec_rows: list[dict[str, Any]] = []
    if rec_kinds:
        rec_rows = index.query_catalog_records(
            permitted_scopes=effective_scopes,
            project_id=project_id,
            kinds=rec_kinds,
            statuses=statuses,
            include_archived=include_archived,
            query=query or None,
            limit=500,
        )
    note_rows: list[dict[str, Any]] = []
    if want_notes and (not statuses or "current" in statuses):
        note_rows = index.query_catalog_notes(
            permitted_scopes=effective_scopes,
            project_id=project_id,
            query=query or None,
            limit=200,
        )

    candidates = [r for r in (rec_rows + note_rows) if r["id"] not in cursor_exclude_ids]
    candidate_count = len(candidates)

    rel_ids = [r["id"] for r in candidates if r["kind"] != "note"]
    relations_map = index.get_permitted_relations_batch(rel_ids, effective_scopes)

    scored_rows: list[tuple[tuple[Any, ...], dict[str, Any], float | None]] = []
    if query:
        bm25_norm = _normalize_bm25(candidates)
        now = utc_now()
        req_kinds_set = set(kinds) if kinds else None
        req_statuses_set = set(statuses) if statuses else None
        for r in candidates:
            sc = score_query_candidate(
                text_relevance=bm25_norm.get(r["id"], 0.5),
                record_project_id=r.get("project_id"),
                requested_project_id=project_id,
                record_kind=r["kind"],
                record_status=r["status"],
                requested_kinds=req_kinds_set,
                requested_statuses=req_statuses_set,
                updated_at=r["updated_at"],
                record_type=r.get("record_type") or r["kind"],
                has_permitted_relation=bool(relations_map.get(r["id"])),
                now=now,
            )
            skey = (-round(sc, 6), _invert_iso_for_desc(r["updated_at"]), r["id"])
            scored_rows.append((skey, r, sc))
        scored_rows.sort(key=lambda item: item[0])
    else:
        for r in candidates:
            skey = _baseline_sort_key(r)
            scored_rows.append((skey, r, None))
        scored_rows.sort(key=lambda item: item[0])

    # Apply keyset cursor filter strictly after deterministic ordering
    if cursor_last_key is not None:
        last_tuple = tuple(cursor_last_key)
        scored_rows = [item for item in scored_rows if item[0] > last_tuple]

    page_slice = scored_rows[: limit + 1]
    entry_dicts = [
        _row_to_catalog_entry(r, relations_map=relations_map, score=sc) for _, r, sc in page_slice
    ]
    _assert_entries_permitted(entry_dicts, effective_scopes)

    resp_obj: dict[str, Any] = {
        "version": CATALOG_VERSION,
        "scope_ids": effective_scopes,
        "project_id": project_id,
        "counts": counts,
        "entries": [],
        "page": {"limit": limit, "next_cursor": None, "has_more": False},
        "budget": {"max_bytes": max_bytes, "serialized_bytes": 0, "truncated": False},
        "diagnostics": {},
    }

    effective_budget = max(2_048, max_bytes - 220)
    _, truncated_by_budget = fit_entries_to_budget(
        base_envelope=resp_obj,
        entries=entry_dicts,
        max_bytes=effective_budget,
        max_entries=limit,
        entries_target=resp_obj["entries"],
    )

    returned_count = len(resp_obj["entries"])
    has_more = returned_count < len(scored_rows)
    next_cursor: str | None = None

    if has_more and returned_count > 0:
        last_key = list(scored_rows[returned_count - 1][0])
        cursor_id = new_id("cur")
        index.save_cursor(
            cursor_id=cursor_id,
            version=CATALOG_VERSION,
            context_id=ctx["context_id"],
            client_id=client.client_id,
            scope_hash=scope_hash,
            project_id=project_id,
            filter_hash=filter_hash,
            payload={
                "mode": "query" if query else "baseline",
                "last_key": last_key,
                "exclude_ids": sorted(cursor_exclude_ids),
            },
            issued_at=utc_now_iso(),
            expires_at=ctx["expires_at"],
        )
        next_cursor = cursor_id

    resp_obj["page"] = {
        "limit": limit,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    resp_obj["diagnostics"] = CatalogDiagnostics(
        operation="catalog_page",
        elapsed_ms=elapsed_ms,
        candidate_count=candidate_count,
        permitted_candidate_count=candidate_count,
        returned_count=returned_count,
        response_bytes=0,
        truncated=truncated_by_budget or has_more,
        cursor_present=next_cursor is not None,
    ).to_dict()
    actual_bytes = serialized_utf8_bytes(resp_obj)
    resp_obj["budget"] = {
        "max_bytes": max_bytes,
        "serialized_bytes": actual_bytes,
        "truncated": truncated_by_budget or has_more,
    }
    resp_obj["diagnostics"]["response_bytes"] = actual_bytes
    return resp_obj
