"""Comprehensive tests for the Memory Retrieval Catalog (Sections 18-19)."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ai_memory.catalog import (
    DESCRIPTION_MAX_CHARS,
    extract_short_description,
    project_ordinary_note,
    truncate_unicode,
)
from ai_memory.config import MemoryConfig
from ai_memory.core import MemoryCore
from ai_memory.frontmatter import content_hash, render_markdown
from ai_memory.mcp_server import handle_jsonrpc

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def env(tmp_path: Path):
    config = MemoryConfig(data_root=tmp_path / "memory-home", repo_root=REPO)
    core = MemoryCore(config)
    owner, _ = core.access.create_token(
        label="owner", allowed_scopes=["*"], can_write=True, can_forget=True
    )
    work, _ = core.access.create_token(
        label="work-agent", allowed_scopes=["shared", "work"], can_write=True, can_forget=False
    )
    personal, _ = core.access.create_token(
        label="personal-agent", allowed_scopes=["shared", "personal"], can_write=True, can_forget=False
    )
    yield {"config": config, "core": core, "owner": owner, "work": work, "personal": personal}
    core.close()


def _open(core: MemoryCore, client, **kwargs) -> dict:
    payload = {"purpose": "catalog test", **kwargs}
    resp = core.dispatch(client=client, operation="open_context", payload=payload)
    assert resp["ok"], resp
    return resp["data"]


def _capture(core: MemoryCore, client, ctx_id: str, scope: str, content: str) -> str:
    ses = core.dispatch(
        client=client,
        operation="start_session",
        context_id=ctx_id,
        idempotency_key=f"ses-{secrets.token_hex(8)}",
        payload={"source_application": "pytest", "capture_coverage": "partial_events", "scope_id": scope},
    )
    assert ses["ok"], ses
    ev = core.dispatch(
        client=client,
        operation="append_events",
        context_id=ctx_id,
        idempotency_key=f"evt-{secrets.token_hex(8)}",
        payload={"session_id": ses["data"]["session_id"], "events": [{"speaker": "user", "content": content}]},
    )
    assert ev["ok"], ev
    return ev["data"]["accepted_ids"][0]


def _add_memory(core: MemoryCore, client, ctx_id: str, scope: str, mtype: str, title: str, body: str, **extra) -> str:
    evt_id = _capture(core, client, ctx_id, scope, f"{title}: {body}")
    payload = {
        "type": mtype,
        "scope_id": scope,
        "title": title,
        "body": body,
        "origin": "explicit_user_statement",
        "sources": [{"record_id": evt_id}],
        **extra,
    }
    resp = core.dispatch(
        client=client,
        operation="create_memory",
        context_id=ctx_id,
        idempotency_key=f"mem-{secrets.token_hex(8)}",
        payload=payload,
    )
    assert resp["ok"], resp
    return resp["data"]["record_id"]


def _add_task(core: MemoryCore, client, ctx_id: str, scope: str, title: str, **extra) -> str:
    evt_id = _capture(core, client, ctx_id, scope, f"Task: {title}")
    payload = {
        "scope_id": scope,
        "title": title,
        "body": extra.pop("body", f"Details for {title}"),
        "origin": "explicit_user_statement",
        "sources": [{"record_id": evt_id}],
        **extra,
    }
    resp = core.dispatch(
        client=client,
        operation="create_task",
        context_id=ctx_id,
        idempotency_key=f"task-{secrets.token_hex(8)}",
        payload=payload,
    )
    assert resp["ok"], resp
    return resp["data"]["record_id"]


def _add_project_file(core: MemoryCore, project_id: str, scope: str, title: str, body: str) -> None:
    folder = core.areas.get_area_folder(scope.split("/")[0])
    target = core.config.vault_dir / folder / "Projects" / f"{project_id}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "schema_version": "1.0",
        "id": project_id,
        "type": "project",
        "scope_id": scope,
        "title": title,
        "status": "active",
        "revision": 1,
        "recorded_at": "2026-11-28T10:00:00Z",
        "updated_at": "2026-11-28T10:00:00Z",
        "archived": False,
    }
    rendered = render_markdown(meta, body)
    target.write_text(rendered, encoding="utf-8")
    core.index.upsert_record(
        record_id=project_id,
        kind="project",
        meta=meta,
        body=body,
        file_path=target,
        raw_hash=content_hash(rendered),
    )


def test_deterministic_short_description_and_unicode_truncation():
    body = (
        "# Heading Title\n\n"
        "> Boilerplate generated note\n\n"
        "<!-- hidden comment -->\n"
        "```python\nprint('ignore code block')\n```\n\n"
        "First real prose paragraph with   extra\nwhitespace and details.\n\n"
        "Second paragraph should not be picked."
    )
    desc, trunc = extract_short_description(body)
    assert desc == "First real prose paragraph with extra whitespace and details."
    assert not trunc

    long_unicode = "🚀 " + ("नमस्ते-αβγ-" * 50)
    short, was_trunc = truncate_unicode(long_unicode, DESCRIPTION_MAX_CHARS)
    assert was_trunc
    assert len(short) <= DESCRIPTION_MAX_CHARS
    assert short.endswith("...")


def test_open_context_backward_compatibility_and_catalog_structure(env):
    core, owner = env["core"], env["owner"]
    ctx_data = _open(core, owner)
    ctx_id = ctx_data["context_id"]

    state_id = _add_memory(core, owner, ctx_id, "shared", "state", "Current focus", "Building catalog foundation.")
    dec_id = _add_memory(core, owner, ctx_id, "work", "decision", "Use SQLite FTS5", "Lexical search first.")
    fact_id = _add_memory(core, owner, ctx_id, "shared", "fact", "Deployment host", "Ghostshell runs Ubuntu.")
    task_id = _add_task(core, owner, ctx_id, "work", "Ship catalog v1", status="in_progress", priority="high")
    _add_project_file(core, "prj_catalog01", "work", "Memory Catalog", "Two-stage retrieval catalog project.")

    fresh = _open(core, owner)
    boot = fresh["bootstrap"]

    # Legacy fields preserved
    for key in (
        "introduction",
        "mandatory_workflow",
        "inline_rules",
        "timezone",
        "local_date",
        "allowed_scopes",
        "active_projects",
        "recent_memories",
        "daily_tasks",
        "navigation",
        "retrieval_workflow",
        "catalog",
    ):
        assert key in boot, f"Missing bootstrap key: {key}"

    cat = boot["catalog"]
    assert cat["version"] == 1
    assert cat["counts"]["memories"] == 3
    assert cat["counts"]["tasks_open"] == 1
    assert cat["counts"]["projects"] == 1
    assert cat["budget"]["serialized_bytes"] <= cat["budget"]["max_bytes"]

    key_ids = [e["id"] for e in cat["key_records"]]
    entry_ids = [e["id"] for e in cat["entries"]]
    # Key records include state, decision, active task, project
    assert state_id in key_ids
    assert dec_id in key_ids
    assert task_id in key_ids
    assert "prj_catalog01" in key_ids
    # Remaining entries include fact and NEVER duplicate key_records
    assert fact_id in entry_ids
    assert not (set(key_ids) & set(entry_ids))

    # Stable repeated calls return exact same order
    again = _open(core, owner)["bootstrap"]["catalog"]
    assert [e["id"] for e in again["key_records"]] == key_ids
    assert [e["id"] for e in again["entries"]] == entry_ids


def test_cursor_pagination_no_duplicates_or_gaps_and_tamper_rejection(env):
    core, owner, work = env["core"], env["owner"], env["work"]
    ctx_id = _open(core, owner)["context_id"]

    created_facts: list[str] = []
    for i in range(12):
        fid = _add_memory(
            core,
            owner,
            ctx_id,
            "shared",
            "fact",
            f"Fact number {i:02d}",
            f"Deterministic body content for item {i:02d}.",
        )
        created_facts.append(fid)

    # Page 1 via open_context with catalog_limit=5
    open1 = _open(core, owner, catalog_limit=5)
    c1 = open1["bootstrap"]["catalog"]
    assert len(c1["entries"]) == 5
    assert c1["page"]["has_more"] is True
    cur1 = c1["page"]["next_cursor"]
    assert cur1 is not None

    # Page 2 via catalog_page
    p2_resp = core.dispatch(
        client=owner,
        operation="catalog_page",
        context_id=open1["context_id"],
        payload={"cursor": cur1, "limit": 5},
    )
    assert p2_resp["ok"], p2_resp
    p2 = p2_resp["data"]
    assert len(p2["entries"]) == 5
    assert p2["page"]["has_more"] is True
    cur2 = p2["page"]["next_cursor"]

    # Page 3 via catalog_page
    p3_resp = core.dispatch(
        client=owner,
        operation="catalog_page",
        context_id=open1["context_id"],
        payload={"cursor": cur2, "limit": 5},
    )
    assert p3_resp["ok"], p3_resp
    p3 = p3_resp["data"]
    assert len(p3["entries"]) == 2
    assert p3["page"]["has_more"] is False
    assert p3["page"]["next_cursor"] is None

    all_ids = [e["id"] for e in c1["entries"] + p2["entries"] + p3["entries"]]
    assert len(all_ids) == len(set(all_ids)) == 12
    assert set(all_ids) == set(created_facts)

    # Tampered cursor rejected
    bad_cur = core.dispatch(
        client=owner,
        operation="catalog_page",
        context_id=open1["context_id"],
        payload={"cursor": "cur_tampered_fake", "limit": 5},
    )
    assert not bad_cur["ok"]
    assert bad_cur["error"]["code"] == "validation_failed"

    # Cursor from another context rejected
    other_ctx = _open(core, owner)["context_id"]
    wrong_ctx = core.dispatch(
        client=owner,
        operation="catalog_page",
        context_id=other_ctx,
        payload={"cursor": cur1, "limit": 5},
    )
    assert not wrong_ctx["ok"]
    assert wrong_ctx["error"]["code"] == "validation_failed"

    # Cursor with changed filter rejected
    changed_filter = core.dispatch(
        client=owner,
        operation="catalog_page",
        context_id=open1["context_id"],
        payload={"cursor": cur1, "limit": 5, "query": "Fact"},
    )
    assert not changed_filter["ok"]
    assert changed_filter["error"]["code"] == "validation_failed"

    # Cursor with narrowed credential scopes rejected
    narrowed = replace(owner, allowed_scopes=("work",))
    narrow_resp = core.dispatch(
        client=narrowed,
        operation="catalog_page",
        context_id=open1["context_id"],
        payload={"cursor": cur1, "limit": 5},
    )
    assert not narrow_resp["ok"]


def test_privacy_scope_isolation_relations_and_unauthorized_project(env):
    core, owner, work = env["core"], env["owner"], env["work"]
    owner_ctx = _open(core, owner)["context_id"]

    # Create private personal project, memory, task, and ordinary note
    _add_project_file(core, "prj_secret99", "personal", "Secret Personal Plan", "Top secret personal goal.")
    priv_mem = _add_memory(
        core,
        owner,
        owner_ctx,
        "personal",
        "state",
        "PRIVATE_TITLE_TOKEN",
        "PRIVATE_BODY_SECRET_VALUE",
        project_id="prj_secret99",
    )
    _add_task(core, owner, owner_ctx, "personal", "PRIVATE_TASK_SECRET", status="in_progress")

    # Create a work memory that links to the private personal memory
    work_mem = _add_memory(
        core,
        owner,
        owner_ctx,
        "work",
        "fact",
        "Work Architecture Note",
        "Public work architecture details.",
        relations=[{"type": "related_to", "target_id": priv_mem}],
    )

    # Create an ordinary personal note AND a note trying to widen scope via frontmatter
    priv_note = core.config.vault_dir / "Personal" / "Life" / "diary.md"
    priv_note.write_text("# Private Diary\n\nSECRET_DIARY_LINE\n", encoding="utf-8")
    widened_note = core.config.vault_dir / "Personal" / "Life" / "sneaky.md"
    widened_note.write_text("---\nscope_id: shared\n---\n# Sneaky Note\n\nSNEAKY_CONTENT\n", encoding="utf-8")
    core.index.reconcile_vault(core.config.vault_dir)

    # Work-only client opens context with include_note_catalog=True
    work_open = _open(core, work, include_note_catalog=True)
    dumped = json.dumps(work_open)
    for forbidden in (
        "PRIVATE_TITLE_TOKEN",
        "PRIVATE_BODY_SECRET_VALUE",
        "PRIVATE_TASK_SECRET",
        "SECRET_DIARY_LINE",
        "SNEAKY_CONTENT",
        "prj_secret99",
        priv_mem,
    ):
        assert forbidden not in dumped, f"Privacy leak detected: {forbidden}"

    # Verify work_mem appears, and its relations list does NOT contain priv_mem
    cat = work_open["bootstrap"]["catalog"]
    all_work_entries = cat["key_records"] + cat["entries"]
    found_work = [e for e in all_work_entries if e["id"] == work_mem]
    assert len(found_work) == 1
    assert not found_work[0].get("relations")
    assert cat["counts"]["tasks_open"] == 0
    assert cat["counts"]["projects"] == 0

    # Requesting denied project_id returns empty permitted view without leaking existence
    denied_proj = _open(core, work, project_id="prj_secret99")
    assert denied_proj["bootstrap"]["catalog"]["counts"]["memories"] == 0
    assert denied_proj["bootstrap"]["catalog"]["key_records"] == []
    assert denied_proj["bootstrap"]["catalog"]["entries"] == []
    assert "Secret Personal Plan" not in json.dumps(denied_proj)


def test_ordinary_notes_reconciliation_rebuild_and_malformed_frontmatter(env):
    core, owner = env["core"], env["owner"]
    note_path = core.config.vault_dir / "Shared" / "Knowledge" / "architecture-notes.md"
    note_path.write_text(
        "---\ntags: [Architecture, SQLite]\n---\n# Architecture Notes\n\nTwo-stage retrieval keeps startup fast.\n",
        encoding="utf-8",
    )
    bad_note = core.config.vault_dir / "Shared" / "Knowledge" / "malformed.md"
    bad_note.write_text("---\n: [unclosed yaml\n---\nBroken note", encoding="utf-8")

    core.index.reconcile_vault(core.config.vault_dir)

    # Malformed note does not break open_context
    ctx_data = _open(core, owner, include_note_catalog=True)
    ctx_id = ctx_data["context_id"]
    cat = ctx_data["bootstrap"]["catalog"]
    initial_note_count = cat["counts"]["notes"]
    assert initial_note_count >= 1
    note_entries = [e for e in cat["entries"] if e["kind"] == "note"]
    arch_notes = [e for e in note_entries if e.get("path") == "/Shared/Knowledge/architecture-notes.md"]
    assert len(arch_notes) == 1
    assert arch_notes[0]["title"] == "Architecture Notes"
    assert "Two-stage retrieval" in arch_notes[0]["short_description"]
    assert "sqlite" in arch_notes[0]["tags"]
    assert all("malformed.md" not in (e.get("path") or "") for e in note_entries)

    # Query catalog_page for ordinary note via FTS
    q_resp = core.dispatch(
        client=owner,
        operation="catalog_page",
        context_id=ctx_id,
        payload={"query": "retrieval", "kinds": ["note"], "include_notes": True},
    )
    assert q_resp["ok"], q_resp
    assert len(q_resp["data"]["entries"]) == 1
    assert q_resp["data"]["entries"][0]["path"] == "/Shared/Knowledge/architecture-notes.md"

    # Delete note -> reconciliation removes it
    note_path.unlink()
    core.index.reconcile_vault(core.config.vault_dir)
    after_del = _open(core, owner, include_note_catalog=True)["bootstrap"]["catalog"]
    assert after_del["counts"]["notes"] == initial_note_count - 1

    # Rebuild twice produces identical catalog rows
    _add_memory(core, owner, ctx_id, "shared", "fact", "Rebuild check", "Stable rebuild body.")
    core.index.rebuild_from_vault(core.config.vault_dir)
    r1 = core.index.query_catalog_records(permitted_scopes=["*"], limit=50)
    core.index.rebuild_from_vault(core.config.vault_dir)
    r2 = core.index.query_catalog_records(permitted_scopes=["*"], limit=50)
    assert r1 == r2


def test_read_records_batch_authorization_and_bounds(env):
    core, owner, work = env["core"], env["owner"], env["work"]
    owner_ctx = _open(core, owner)["context_id"]
    m_shared = _add_memory(core, owner, owner_ctx, "shared", "fact", "Shared Fact", "A" * 500)
    m_priv = _add_memory(core, owner, owner_ctx, "personal", "fact", "Private Fact", "SECRET_PERSONAL")

    work_ctx = _open(core, work)["context_id"]
    batch = core.dispatch(
        client=work,
        operation="read_records",
        context_id=work_ctx,
        payload={
            "record_ids": [m_shared, m_priv, "mem_does_not_exist"],
            "max_chars_per_record": 200,
            "total_max_chars": 300,
        },
    )
    assert batch["ok"], batch
    data = batch["data"]
    assert data["requested_count"] == 3
    assert data["succeeded_count"] == 1
    assert data["results"][0]["ok"] is True
    assert len(data["results"][0]["data"]["body"]) == 200
    assert data["results"][0]["data"]["truncated"] is True
    # Private and nonexistent return identical not_found_or_unavailable error (no leak)
    assert data["results"][1]["ok"] is False
    assert data["results"][1]["error"]["code"] == "not_found_or_unavailable"
    assert data["results"][2]["ok"] is False
    assert data["results"][2]["error"]["code"] == "not_found_or_unavailable"
    assert "SECRET_PERSONAL" not in json.dumps(batch)

    # More than 10 IDs rejected
    too_many = core.dispatch(
        client=work,
        operation="read_records",
        context_id=work_ctx,
        payload={"record_ids": [f"mem_{i}" for i in range(11)]},
    )
    assert not too_many["ok"]
    assert too_many["error"]["code"] == "validation_failed"


def test_legacy_db_additive_migration_backfill(tmp_path: Path):
    """Simulate opening an existing pre-catalog SQLite DB and verify idempotent additive migration."""
    config = MemoryConfig(data_root=tmp_path / "legacy-home", repo_root=REPO)
    core1 = MemoryCore(config)
    owner, _ = core1.access.create_token(label="owner", allowed_scopes=["*"], can_write=True)
    ctx_id = _open(core1, owner)["context_id"]
    mid = _add_memory(core1, owner, ctx_id, "shared", "fact", "Legacy Fact", "Migrated description text.")
    core1.close()

    # Reset excerpt_version & short_description and remove catalog_schema_version meta to simulate pre-catalog DB
    conn = sqlite3.connect(str(config.db_path))
    conn.execute("UPDATE records SET short_description = '', excerpt_version = ''")
    conn.execute("DELETE FROM meta WHERE key IN ('catalog_schema_version', 'excerpt_version')")
    conn.commit()
    conn.close()

    core2 = MemoryCore(config)
    try:
        rec = core2.index.get_record(mid)
        assert rec is not None
        assert "Migrated description text." in rec["short_description"]
        assert core2.index.get_meta("catalog_schema_version") == "1"
    finally:
        core2.close()


def test_byte_budget_enforcement_and_mcp_tool_discovery(env):
    core, owner = env["core"], env["owner"]
    ctx_id = _open(core, owner)["context_id"]
    for i in range(25):
        _add_memory(
            core,
            owner,
            ctx_id,
            "shared",
            "fact",
            f"Budget Fact {i:02d} — 🚀",
            f"Paragraph {i:02d} " + ("detail " * 80),
        )

    # Tight budget forces truncation and emits cursor without exceeding max_bytes
    tight = _open(core, owner, max_bytes=8000)
    cat = tight["bootstrap"]["catalog"]
    assert cat["budget"]["serialized_bytes"] <= 8000
    assert cat["budget"]["truncated"] is True
    assert cat["page"]["has_more"] is True
    assert cat["page"]["next_cursor"] is not None

    # Verify MCP tools/list exposes catalog_page and read_records
    tools_resp = handle_jsonrpc(core, owner, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert {"open_context", "catalog_page", "read_records", "search_memory", "read_page"} <= tool_names


def test_scale_1000_records_query_plan_and_latency(env):
    """Benchmark 1,000 synthetic records: verify index usage, bounded startup <= 16 KiB, and low latency."""
    core, owner, work = env["core"], env["owner"], env["work"]
    now_iso = "2026-11-28T10:00:00Z"

    # Bulk-insert 1,000 synthetic records directly into SQLite index to test query/ranking/budget scaling
    with core.index._lock:
        for i in range(1000):
            scope = ("shared", "work", "personal")[i % 3]
            kind = "memory" if i % 4 != 0 else "task"
            rtype = "fact" if kind == "memory" else "task"
            status = "current" if kind == "memory" else ("done" if i % 8 == 0 else "next")
            rid = f"{'mem' if kind == 'memory' else 'task'}_synth{i:05d}"
            meta = {"id": rid, "type": rtype, "scope_id": scope, "title": f"Synthetic {i}", "status": status, "revision": 1}
            core.index._conn.execute(
                """
                INSERT INTO records(
                    id, kind, record_type, scope_id, project_id, title, status, origin,
                    revision, file_path, content_hash, archived, recorded_at, updated_at,
                    metadata_json, body_text, short_description, folder, tags_json, excerpt_version
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, 'observation', 1, '/tmp/x.md', 'h', 0, ?, ?, ?, ?, ?, NULL, '[]', '1')
                """,
                (
                    rid,
                    kind,
                    rtype,
                    scope,
                    f"Synthetic Record {i:04d}",
                    status,
                    now_iso,
                    f"2026-11-{(i % 28) + 1:02d}T10:{i % 60:02d}:00Z",
                    json.dumps(meta),
                    f"Full body text for synthetic record {i} " + ("x" * 1000),
                    f"Short summary for synthetic record {i:04d}.",
                ),
            )
            core.index._conn.execute(
                "INSERT INTO records_fts(id, title, body_text, scope_id) VALUES (?, ?, ?, ?)",
                (rid, f"Synthetic Record {i:04d}", f"keyword{i} synthetic body", scope),
            )
        core.index._conn.commit()

    # Check EXPLAIN QUERY PLAN uses our compound index
    plan = core.index.explain_query_plan(
        "SELECT id, title FROM records WHERE scope_id = ? AND archived = 0 ORDER BY updated_at DESC, id ASC LIMIT 30",
        ("work",),
    )
    assert any("idx_records_scope" in line for line in plan), plan

    t0 = time.perf_counter()
    res = _open(core, work)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    cat = res["bootstrap"]["catalog"]
    assert cat["budget"]["serialized_bytes"] <= 8_000
    assert cat["page"]["has_more"] is True
    assert elapsed_ms < 500.0, f"open_context took too long: {elapsed_ms:.1f}ms"


def test_compact_vs_expanded_open_context_and_exact_byte_measurement(env):
    """WP1 acceptance: compact defaults (<=8 KiB, v2, current_focus, bounded tasks), expanded rollback, exact bytes."""
    core, owner, work = env["core"], env["owner"], env["work"]
    ctx_id = _open(core, owner)["context_id"]

    # Populate across scopes so we verify compact caps and scope isolation
    for i in range(6):
        _add_memory(core, owner, ctx_id, "shared", "state", f"State {i}", f"Current state detail {i} " + ("w" * 200))
        _add_memory(core, owner, ctx_id, "personal", "decision", f"Private Decision {i}", f"SECRET_PRIV_DEC_{i}")
        _add_task(core, owner, ctx_id, "work", f"Work Task {i}", status="in_progress", priority="high")
        _add_project_file(core, f"prj_w{i:02d}", "work", f"Work Project {i}", f"Work project description {i}")

    # Invalid detail_level rejected with stable error code
    bad = core.dispatch(client=owner, operation="open_context", payload={"purpose": "bad", "detail_level": "verbose"})
    assert not bad["ok"]
    assert bad["error"]["code"] == "invalid_detail_level"

    # Default compact mode
    compact = _open(core, work)
    assert compact["bootstrap_mode"] == "compact"
    boot = compact["bootstrap"]
    assert boot["bootstrap_version"] == 2
    assert boot["bootstrap_mode"] == "compact"
    assert boot["recent_memories"] == []
    assert boot["profile_excerpt"] is None
    assert len(boot["current_focus"]) <= 3
    for cf in boot["current_focus"]:
        assert len(cf["short_description"]) <= 160
        assert cf["scope_id"] in ("shared", "work")
    assert len(boot["active_projects"]) <= 3
    for bucket_items in boot["daily_tasks"].values():
        assert len(bucket_items) <= 3
    cat = boot["catalog"]
    assert cat["diagnostics"]["detail_level"] == "compact"
    assert cat["budget"]["max_bytes"] == 8_000
    assert cat["budget"]["serialized_bytes"] <= 8_000
    # Exact serialized byte measurement check
    measured = len(json.dumps(boot, ensure_ascii=False).encode("utf-8"))
    assert cat["budget"]["serialized_bytes"] == measured
    assert cat["diagnostics"]["response_bytes"] == measured
    # Zero cross-scope leakage in current_focus/tasks/projects/catalog
    assert "SECRET_PRIV_DEC_" not in json.dumps(compact)

    # Expanded mode rollback reproduces legacy caps
    expanded = _open(core, owner, detail_level="expanded")
    assert expanded["bootstrap_mode"] == "expanded"
    eboot = expanded["bootstrap"]
    assert eboot["bootstrap_mode"] == "expanded"
    assert len(eboot["recent_memories"]) > 0
    assert eboot["profile_excerpt"] is not None
    assert len(eboot["active_projects"]) == 6
    assert len(eboot["daily_tasks"]["in_progress"]) == 6
    assert eboot["catalog"]["budget"]["max_bytes"] == 16_000
    assert eboot["catalog"]["diagnostics"]["detail_level"] == "expanded"

    # Explicit larger catalog_limit/max_bytes override honored within server hard bounds
    override = _open(core, owner, detail_level="compact", catalog_limit=20, max_bytes=20_000)
    assert override["bootstrap"]["catalog"]["budget"]["max_bytes"] == 20_000
    assert override["bootstrap"]["catalog"]["page"]["limit"] == 20
