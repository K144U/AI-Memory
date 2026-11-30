"""Acceptance tests for WP2 (read_document), WP3 (answer_memory), WP4 (telemetry), and sync_document."""

from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3

import pytest

from ai_memory.answering import GeminiAnswerProvider
from ai_memory.config import MemoryConfig
from ai_memory.core import MemoryCore
from ai_memory.documents import extraction_cache_path
from ai_memory.mcp_server import handle_jsonrpc
from ai_memory.provider_config import configured_answer_provider
from ai_memory.worker import BackgroundWorker

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def env(tmp_path: Path):
    config = MemoryConfig(data_root=tmp_path / "memory-home", repo_root=REPO)
    core = MemoryCore(config)
    owner, _ = core.access.create_token(label="owner", allowed_scopes=["*"], can_write=True, can_forget=True)
    work, _ = core.access.create_token(label="work-agent", allowed_scopes=["shared", "work"], can_write=True)
    personal, _ = core.access.create_token(label="personal-agent", allowed_scopes=["shared", "personal"], can_write=True)
    yield {"config": config, "core": core, "owner": owner, "work": work, "personal": personal, "tmp_path": tmp_path}
    core.close()


def _open(core: MemoryCore, client, **kwargs) -> dict:
    resp = core.dispatch(client=client, operation="open_context", payload={"purpose": "test", **kwargs})
    assert resp["ok"], resp
    return resp["data"]


def _sync_md(core: MemoryCore, client, ctx_id: str, scope: str, source_key: str, text: str, **extra) -> dict:
    raw = text.encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    payload = {
        "scope_id": scope,
        "source_key": source_key,
        "original_filename": Path(source_key).name,
        "title": f"Doc {source_key}",
        "media_type": "text/markdown",
        "sha256": sha,
        "content_base64": base64.b64encode(raw).decode("ascii"),
        **extra,
    }
    idem = extra.pop("idempotency_key", f"sync-{secrets.token_hex(8)}")
    return core.dispatch(client=client, operation="sync_document", context_id=ctx_id, idempotency_key=idem, payload=payload)


# -- WP2 & sync_document tests ------------------------------------------------


def test_read_document_pagination_cursors_pending_failed_and_privacy(env):
    core, owner, work, personal = env["core"], env["owner"], env["work"], env["personal"]
    p_ctx = _open(core, personal)["context_id"]
    w_ctx = _open(core, work)["context_id"]

    # Create a large personal markdown document
    body_text = ("Line with alpha protocol details and training plan.\n" * 40) + "FINAL_SENTINEL_MARKER"
    synced = _sync_md(core, personal, p_ctx, "personal", "fitness/plan.md", body_text)
    assert synced["ok"], synced
    doc_id = synced["data"]["document_id"]
    assert synced["data"]["action"] == "created"

    # Pending extraction returns retryable document_processing without leaking content
    pending = core.dispatch(
        client=personal, operation="read_document", context_id=p_ctx, payload={"document_id": doc_id}
    )
    assert not pending["ok"]
    assert pending["error"]["code"] == "document_processing"
    assert pending["error"]["retryable"] is True
    assert "FINAL_SENTINEL_MARKER" not in json.dumps(pending)

    # Run extraction worker
    BackgroundWorker(core).run_once()

    # Out-of-scope work client sees identical not_found_or_unavailable as missing doc
    denied = core.dispatch(
        client=work, operation="read_document", context_id=w_ctx, payload={"document_id": doc_id}
    )
    missing = core.dispatch(
        client=work, operation="read_document", context_id=w_ctx, payload={"document_id": "doc_nonexistent99"}
    )
    assert not denied["ok"] and not missing["ok"]
    assert denied["error"]["code"] == "not_found_or_unavailable"
    assert missing["error"]["code"] == "not_found_or_unavailable"
    assert "FINAL_SENTINEL_MARKER" not in json.dumps(denied)

    # Path input rejected
    path_attempt = core.dispatch(
        client=personal, operation="read_document", context_id=p_ctx, payload={"document_id": "../config/credentials.json"}
    )
    assert not path_attempt["ok"]
    assert path_attempt["error"]["code"] == "validation_failed"

    # Non-document ID rejected
    ses = core.dispatch(
        client=personal,
        operation="start_session",
        context_id=p_ctx,
        idempotency_key="ses-1",
        payload={"source_application": "pytest", "capture_coverage": "partial_events", "scope_id": "personal"},
    )["data"]["session_id"]
    non_doc = core.dispatch(
        client=personal, operation="read_document", context_id=p_ctx, payload={"document_id": ses}
    )
    assert not non_doc["ok"]
    assert non_doc["error"]["code"] == "validation_failed"

    # Bounded slice + cursor continuation reconstructs full document text
    p1 = core.dispatch(
        client=personal,
        operation="read_document",
        context_id=p_ctx,
        payload={"document_id": doc_id, "page": 1, "max_chars": 500},
    )
    assert p1["ok"], p1
    assert p1["data"]["truncated"] is True
    assert p1["data"]["next_cursor"] is not None
    collected = p1["data"]["text"]
    cur = p1["data"]["next_cursor"]

    # Mutual exclusion of page + cursor
    both = core.dispatch(
        client=personal,
        operation="read_document",
        context_id=p_ctx,
        payload={"document_id": doc_id, "page": 1, "cursor": cur},
    )
    assert not both["ok"]
    assert both["error"]["code"] == "validation_failed"

    # Tampered cursor rejected
    bad_cur = core.dispatch(
        client=personal,
        operation="read_document",
        context_id=p_ctx,
        payload={"document_id": doc_id, "cursor": "dcur_forged"},
    )
    assert not bad_cur["ok"]
    assert bad_cur["error"]["code"] == "document_cursor_invalid"

    # Cross-context cursor rejected
    other_p_ctx = _open(core, personal)["context_id"]
    wrong_ctx = core.dispatch(
        client=personal,
        operation="read_document",
        context_id=other_p_ctx,
        payload={"document_id": doc_id, "cursor": cur},
    )
    assert not wrong_ctx["ok"]
    assert wrong_ctx["error"]["code"] == "document_cursor_invalid"

    while cur:
        nxt = core.dispatch(
            client=personal,
            operation="read_document",
            context_id=p_ctx,
            payload={"document_id": doc_id, "cursor": cur, "max_chars": 500},
        )
        assert nxt["ok"], nxt
        collected += nxt["data"]["text"]
        cur = nxt["data"]["next_cursor"]
    assert collected == body_text

    # Unsupported binary -> skipped extraction returns document_extraction_failed
    bin_resp = core.dispatch(
        client=personal,
        operation="ingest_document",
        context_id=p_ctx,
        idempotency_key="bin-1",
        payload={
            "scope_id": "personal",
            "original_filename": "blob.bin",
            "media_type": "application/octet-stream",
            "content_base64": base64.b64encode(b"\x00\x01\x02SECRET_BIN").decode("ascii"),
        },
    )
    BackgroundWorker(core).run_once()
    failed_read = core.dispatch(
        client=personal,
        operation="read_document",
        context_id=p_ctx,
        payload={"document_id": bin_resp["data"]["document_id"]},
    )
    assert not failed_read["ok"]
    assert failed_read["error"]["code"] == "document_extraction_failed"
    assert "SECRET_BIN" not in json.dumps(failed_read)


def test_sync_document_lifecycle_conflicts_scope_isolation_and_forget(env):
    core, owner, work, personal = env["core"], env["owner"], env["work"], env["personal"]
    o_ctx = _open(core, owner)["context_id"]
    w_ctx = _open(core, work)["context_id"]
    p_ctx = _open(core, personal)["context_id"]

    # Invalid source keys rejected
    for bad_key in ("/etc/passwd", "../escape.md", "bad\\slash.md", ""):
        r = _sync_md(core, personal, p_ctx, "personal", bad_key, "hello")
        assert not r["ok"]
        assert r["error"]["code"] == "source_key_invalid"

    # Hash mismatch rejected
    bad_sha = core.dispatch(
        client=personal,
        operation="sync_document",
        context_id=p_ctx,
        idempotency_key="bad-sha",
        payload={
            "scope_id": "personal",
            "source_key": "notes/a.md",
            "original_filename": "a.md",
            "media_type": "text/markdown",
            "sha256": "0" * 64,
            "content_base64": base64.b64encode(b"actual text").decode("ascii"),
        },
    )
    assert not bad_sha["ok"]
    assert bad_sha["error"]["code"] == "document_hash_mismatch"

    # 1. Create
    c1 = _sync_md(core, personal, p_ctx, "personal", "fitness/cell_state.md", "# Cell\nGoal: run 5k.\n", idempotency_key="idem-v1")
    assert c1["ok"], c1
    doc_id = c1["data"]["document_id"]
    assert c1["data"]["action"] == "created"
    assert c1["data"]["revision"] == 1
    BackgroundWorker(core).run_once()
    assert extraction_cache_path(core.config, doc_id).is_file()

    # Grab a cursor at rev 2 (after extraction bumped rev to 2)
    cur_read = core.dispatch(
        client=personal,
        operation="read_document",
        context_id=p_ctx,
        payload={"document_id": doc_id, "page": 1, "max_chars": 5},
    )
    stale_cursor = cur_read["data"]["next_cursor"]
    assert stale_cursor is not None

    # 2. Unchanged hash with new idempotency key is a no-op
    c2 = _sync_md(core, personal, p_ctx, "personal", "fitness/cell_state.md", "# Cell\nGoal: run 5k.\n", idempotency_key="idem-v1-again")
    assert c2["ok"], c2
    assert c2["data"]["action"] == "unchanged"
    assert c2["data"]["document_id"] == doc_id
    assert c2["data"]["revision"] == 2  # not incremented

    # 3. Same idempotency key with different bytes -> idempotency_conflict
    conflict_idem = _sync_md(core, personal, p_ctx, "personal", "fitness/cell_state.md", "# Cell\nDifferent!\n", idempotency_key="idem-v1")
    assert not conflict_idem["ok"]
    assert conflict_idem["error"]["code"] == "idempotency_conflict"

    # 4. Stale if_match_revision rejected without overwriting
    stale_rev = _sync_md(
        core,
        personal,
        p_ctx,
        "personal",
        "fitness/cell_state.md",
        "# Cell\nGoal: run 10k.\n",
        mode="if_match_revision",
        if_match_revision=1,
    )
    assert not stale_rev["ok"]
    assert stale_rev["error"]["code"] == "document_revision_conflict"
    assert stale_rev["error"]["details"]["current_revision"] == 2

    # 5. Valid update increments revision, invalidates old cache, invalidates old cursor, preserves prior revision
    upd = _sync_md(
        core,
        personal,
        p_ctx,
        "personal",
        "fitness/cell_state.md",
        "# Cell\nGoal: run 10k.\n",
        mode="if_match_revision",
        if_match_revision=2,
    )
    assert upd["ok"], upd
    assert upd["data"]["action"] == "updated"
    assert upd["data"]["document_id"] == doc_id
    assert upd["data"]["revision"] == 3
    assert not extraction_cache_path(core.config, doc_id).exists()
    assert len(core.journal.list_revisions(doc_id)) >= 1
    assert list((core.config.records_dir / "revisions" / doc_id).glob("att_rev_*"))

    # Stale cursor rejected after revision update
    BackgroundWorker(core).run_once()
    stale_cur_resp = core.dispatch(
        client=personal, operation="read_document", context_id=p_ctx, payload={"document_id": doc_id, "cursor": stale_cursor}
    )
    assert not stale_cur_resp["ok"]
    assert stale_cur_resp["error"]["code"] == "document_cursor_invalid"

    # 6. Cross-scope source_key isolation: same source_key in 'work' creates separate doc
    work_doc = _sync_md(core, work, w_ctx, "work", "fitness/cell_state.md", "# Work note\nSeparate scope.\n")
    assert work_doc["ok"], work_doc
    assert work_doc["data"]["action"] == "created"
    assert work_doc["data"]["document_id"] != doc_id

    # 7. Forget removes current attachment, historical attachment revisions, and extraction cache
    latest_rec = core.index.get_record(doc_id)
    att_path = core.config.records_dir / latest_rec["metadata"]["original_attachment_path"]
    assert att_path.is_file()
    fg = core.dispatch(
        client=owner,
        operation="forget_record",
        context_id=o_ctx,
        idempotency_key="forget-synced-doc",
        payload={"record_id": doc_id, "expected_revision": latest_rec["revision"], "reason": "test cleanup", "confirm_forget": True},
    )
    assert fg["ok"], fg
    assert not att_path.exists()
    assert not extraction_cache_path(core.config, doc_id).exists()
    assert not (core.config.records_dir / "revisions" / doc_id).exists()


# -- WP3 answer_memory tests --------------------------------------------------


def test_answer_memory_local_and_pending_documents(env):
    core, owner, work = env["core"], env["owner"], env["work"]
    o_ctx = _open(core, owner)["context_id"]
    w_ctx = _open(core, work)["context_id"]

    # Empty query rejected
    bad_q = core.dispatch(client=owner, operation="answer_memory", context_id=o_ctx, payload={"query": "   "})
    assert not bad_q["ok"]
    assert bad_q["error"]["code"] == "invalid_query"

    # Empty vault -> evidence_status="none", no fabrication
    empty = core.dispatch(client=owner, operation="answer_memory", context_id=o_ctx, payload={"query": "marathon schedule"})
    assert empty["ok"], empty
    assert empty["data"]["evidence_status"] == "none"
    assert empty["data"]["citations"] == []
    assert empty["data"]["provider"] == "local"

    # Sync a personal doc (extracted) + a pending doc + a work doc
    d_pers = _sync_md(
        core, owner, o_ctx, "personal", "fitness/training.md", "Marathon training schedule uses Zone 2 running on Tuesdays."
    )["data"]["document_id"]
    BackgroundWorker(core).run_once()

    d_pend = _sync_md(
        core, owner, o_ctx, "shared", "guides/marathon.md", "Pending marathon checklist with hydration targets."
    )["data"]["document_id"]
    # Do NOT run worker yet so d_pend stays pending!

    # Owner asks about marathon -> gets local cited answer AND surfaces pending document as partial
    ans = core.dispatch(
        client=owner, operation="answer_memory", context_id=o_ctx, payload={"query": "What is my marathon training schedule?"}
    )
    assert ans["ok"], ans
    assert ans["data"]["provider"] == "local"
    assert ans["data"]["evidence_status"] == "partial"
    assert d_pend in ans["data"]["diagnostics"]["pending_document_ids"]
    assert any(c["record_id"] == d_pers and "Zone 2" in c["quote"] for c in ans["data"]["citations"])

    # Work-only client NEVER sees personal doc content
    w_ans = core.dispatch(
        client=work, operation="answer_memory", context_id=w_ctx, payload={"query": "Zone 2 running marathon"}
    )
    assert w_ans["ok"], w_ans
    assert "Zone 2" not in json.dumps(w_ans)
    assert d_pers not in json.dumps(w_ans)

    # Update document revision & re-extract -> answer reflects updated text and revision
    latest = core.index.get_record(d_pers)
    _sync_md(
        core,
        owner,
        o_ctx,
        "personal",
        "fitness/training.md",
        "Marathon training schedule now uses tempo intervals on Thursdays.",
        mode="if_match_revision",
        if_match_revision=latest["revision"],
    )
    BackgroundWorker(core).run_once()
    ans2 = core.dispatch(
        client=owner, operation="answer_memory", context_id=o_ctx, payload={"query": "marathon training schedule"}
    )
    assert ans2["ok"], ans2
    assert "tempo intervals" in ans2["data"]["answer"]
    updated_cit = [c for c in ans2["data"]["citations"] if c["record_id"] == d_pers][0]
    assert updated_cit["revision"] > latest["revision"]


def test_answer_memory_gemini_scope_gating_validation_and_fallback(tmp_path: Path):
    calls: list[dict] = []

    def make_env(answer_scopes: tuple[str, ...], transport):
        cfg = MemoryConfig(data_root=tmp_path / f"mh-{secrets.token_hex(4)}", repo_root=REPO, gemini_answer_scopes=answer_scopes)
        prov = (
            GeminiAnswerProvider(
                api_key="SECRET_API_KEY_NEVER_LEAK",
                model="gemini-2.5-flash-test",
                allowed_answer_scopes=answer_scopes,
                transport=transport,
            )
            if answer_scopes and "*" not in answer_scopes
            else None
        )
        core = MemoryCore(cfg, answer_provider=prov)
        owner, _ = core.access.create_token(label="owner", allowed_scopes=["*"], can_write=True)
        return core, owner

    # 1. Empty AI_MEMORY_GEMINI_ANSWER_SCOPES -> fail closed, zero transport calls
    core_disabled, owner_d = make_env((), lambda *a: calls.append({"called": True}))
    try:
        ctx_d = _open(core_disabled, owner_d)["context_id"]
        _sync_md(core_disabled, owner_d, ctx_d, "shared", "s/doc.md", "Shared alpha note.")
        BackgroundWorker(core_disabled).run_once()
        denied = core_disabled.dispatch(
            client=owner_d, operation="answer_memory", context_id=ctx_d, payload={"query": "Shared alpha", "provider": "gemini"}
        )
        assert not denied["ok"]
        assert denied["error"]["code"] == "external_processing_not_allowed"
        assert calls == []
    finally:
        core_disabled.close()

    # 2. Approved only for 'shared'; evidence contains 'personal' -> fail closed, zero transport calls
    def ok_transport(url, body_obj, headers, timeout):
        calls.append({"url": url, "body": body_obj})
        prompt_text = body_obj["contents"][0]["parts"][0]["text"]
        ev = json.loads(prompt_text.split("Evidence: ", 1)[1])
        first = ev[0]
        quote = first["text"].strip()[:100]
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "answer": f"Grounded: {quote}",
                                        "evidence_status": "sufficient",
                                        "missing_information": None,
                                        "citations": [
                                            {
                                                "record_id": first["record_id"],
                                                "revision": first["revision"],
                                                "page": first.get("page"),
                                                "quote": quote,
                                            }
                                        ],
                                    }
                                )
                            }
                        ]
                    }
                }
            ],
            "usageMetadata": {"promptTokenCount": 210, "candidatesTokenCount": 40, "totalTokenCount": 250},
        }

    core_g, owner_g = make_env(("shared",), ok_transport)
    try:
        ctx_g = _open(core_g, owner_g)["context_id"]
        _sync_md(core_g, owner_g, ctx_g, "personal", "p/secret.md", "PRIVATE_UNAPPROVED_TOKEN beta details.")
        _sync_md(core_g, owner_g, ctx_g, "shared", "s/public.md", "Shared beta architecture details.")
        _sync_md(core_g, owner_g, ctx_g, "shared", "s/unrelated.md", "Completely unrelated gardening topic.")
        BackgroundWorker(core_g).run_once()

        # Mixed scopes including 'personal' -> rejected BEFORE transport is called
        blocked = core_g.dispatch(
            client=owner_g, operation="answer_memory", context_id=ctx_g, payload={"query": "beta", "provider": "gemini"}
        )
        assert not blocked["ok"]
        assert blocked["error"]["code"] == "external_processing_not_allowed"
        assert calls == []

        # Scoped to 'shared' only -> succeeds, sends ONLY selected evidence, records exact usage (absent cache remains None)
        ok_resp = core_g.dispatch(
            client=owner_g,
            operation="answer_memory",
            context_id=ctx_g,
            payload={"query": "beta architecture", "scopes": ["shared"], "provider": "gemini"},
        )
        assert ok_resp["ok"], ok_resp
        assert len(calls) == 1
        sent_prompt = calls[0]["body"]["contents"][0]["parts"][0]["text"]
        assert "Shared beta architecture details." in sent_prompt
        assert "PRIVATE_UNAPPROVED_TOKEN" not in sent_prompt
        assert "gardening" not in sent_prompt
        assert ok_resp["data"]["provider"] == "gemini"
        assert ok_resp["data"]["usage"]["provider_total_tokens"] == 250
        assert ok_resp["data"]["usage"]["provider_cache_tokens"] is None  # absent counter remains None, not 0

        # 3. Bad/hallucinated citation or transport error -> safe local fallback, no secret leak
        for bad_transport in [
            # Unknown citation ID
            lambda *a: {"candidates": [{"content": {"parts": [{"text": json.dumps({"answer": "Hi", "evidence_status": "sufficient", "citations": [{"record_id": "doc_fake", "quote": "nope"}]})}]}}]},
            # Invented quote not in evidence
            lambda *a: {"candidates": [{"content": {"parts": [{"text": json.dumps({"answer": "Hi", "evidence_status": "sufficient", "citations": [{"record_id": ok_resp["data"]["citations"][0]["record_id"], "quote": "INVENTED QUOTE"}]})}]}}]},
            # Malformed JSON
            lambda *a: {"candidates": [{"content": {"parts": [{"text": "{not valid json"}]}}]},
            # Timeout / transport exception containing secret
            lambda *a: (_ for _ in ()).throw(TimeoutError("timeout with SECRET_API_KEY_NEVER_LEAK")),
        ]:
            core_g.answer_provider = GeminiAnswerProvider(
                api_key="SECRET_API_KEY_NEVER_LEAK",
                model="gemini-2.5-flash-test",
                allowed_answer_scopes=("shared",),
                transport=bad_transport,
            )
            fb = core_g.dispatch(
                client=owner_g,
                operation="answer_memory",
                context_id=ctx_g,
                payload={"query": "beta architecture", "scopes": ["shared"], "provider": "gemini"},
            )
            assert fb["ok"], fb
            assert fb["data"]["provider"] == "local"
            assert "provider_error" in fb["data"]
            assert "SECRET_API_KEY_NEVER_LEAK" not in json.dumps(fb)
            assert len(fb["data"]["citations"]) >= 1
    finally:
        core_g.close()

    # Consolidation scopes do NOT enable answer provider when AI_MEMORY_GEMINI_ANSWER_SCOPES is empty
    cfg_empty = MemoryConfig(data_root=tmp_path / "cfg-empty", repo_root=REPO, gemini_answer_scopes=())
    assert configured_answer_provider(cfg_empty) is None


# -- WP4 Telemetry & Tool Profile tests ---------------------------------------


def test_telemetry_privacy_permissions_failure_isolation_and_compaction(env, monkeypatch):
    core, owner, work = env["core"], env["owner"], env["work"]
    o_ctx = _open(core, owner)["context_id"]
    w_ctx = _open(core, work)["context_id"]

    # Trigger success, validation failure, and auth denial with distinctive sensitive strings
    secret_query = "ULTRA_SECRET_QUERY_STRING_999"
    core.dispatch(client=owner, operation="answer_memory", context_id=o_ctx, payload={"query": secret_query})
    core.dispatch(client=owner, operation="open_context", payload={"purpose": "x", "detail_level": "invalid"})
    core.dispatch(client=work, operation="usage_metrics", context_id=w_ctx, payload={})

    # Verify zero content stored in operation_metrics table
    with core.index._lock:
        rows = core.index._conn.execute("SELECT * FROM operation_metrics").fetchall()
    assert len(rows) >= 4
    dumped_rows = json.dumps([dict(r) for r in rows])
    assert secret_query not in dumped_rows
    outcomes = {r["outcome"] for r in rows}
    assert {"ok", "validation_error", "authorization_error"} <= outcomes

    # Non-owner client denied usage_metrics
    denied = core.dispatch(client=work, operation="usage_metrics", context_id=w_ctx, payload={})
    assert not denied["ok"]
    assert denied["error"]["code"] == "metrics_forbidden"

    # Owner gets aggregate-only report with explicitly labeled approximate tokens
    report = core.dispatch(client=owner, operation="usage_metrics", context_id=o_ctx, payload={"interval": "day"})
    assert report["ok"], report
    data = report["data"]
    assert data["call_count"] >= 4
    assert data["estimated_response_tokens_approx"]["is_estimate"] is True
    assert "by_day" in data
    assert secret_query not in json.dumps(report)

    # Retention compaction aggregates old rows and deletes expired raw rows without touching memory records
    with core.index._lock:
        core.index._conn.execute(
            "UPDATE operation_metrics SET recorded_at = '2020-01-01T00:00:00Z' WHERE operation = 'answer_memory'"
        )
        core.index._conn.commit()
    comp = core.dispatch(
        client=owner,
        operation="usage_metrics",
        context_id=o_ctx,
        payload={"run_compaction": True, "retention_days": 30},
    )
    assert comp["ok"], comp
    assert comp["data"]["compaction"]["compacted_rows"] >= 1
    with core.index._lock:
        old_raw = core.index._conn.execute(
            "SELECT COUNT(*) AS c FROM operation_metrics WHERE recorded_at < '2021-01-01T00:00:00Z'"
        ).fetchone()["c"]
        daily_cnt = core.index._conn.execute("SELECT COUNT(*) AS c FROM operation_metrics_daily").fetchone()["c"]
    assert old_raw == 0
    assert daily_cnt >= 1

    # Metrics failure NEVER fails a normal read/write operation
    def broken_metric(**kwargs):
        raise sqlite3.OperationalError("simulated metrics DB lock")

    monkeypatch.setattr(core.index, "record_operation_metric", broken_metric)
    still_ok = core.dispatch(client=owner, operation="search_memory", context_id=o_ctx, payload={"query": "anything"})
    assert still_ok["ok"], still_ok

    # MCP tool profiles expose everyday subset vs full/admin set
    everyday = handle_jsonrpc(core, owner, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, tool_profile="everyday")
    full = handle_jsonrpc(core, owner, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, tool_profile="full")
    ev_names = {t["name"] for t in everyday["result"]["tools"]}
    full_names = {t["name"] for t in full["result"]["tools"]}
    assert {"open_context", "answer_memory", "read_document", "sync_document"} <= ev_names
    assert "usage_metrics" not in ev_names
    assert "vault_remove" not in ev_names
    assert {"usage_metrics", "vault_remove", "read_document", "answer_memory", "sync_document"} <= full_names
