"""Acceptance cases previously missing from the maintained consolidation suite."""
import pytest

from ai_memory.worker import BackgroundWorker
from test_contracts import setup, call


def capture(core, owner, ctx, text):
    session = call(core, owner, ctx, "start_session", {
        "source_application": "regression", "capture_coverage": "partial_events", "scope_id": "personal",
    })["data"]["session_id"]
    event = call(core, owner, ctx, "append_events", {
        "session_id": session, "events": [{"speaker": "user", "content": text}],
    })["data"]["accepted_ids"][0]
    return session, event


def memory(core, owner, ctx, event, type="state", title="Go experiment", **extra):
    result = call(core, owner, ctx, "create_memory", {
        "type": type, "scope_id": "personal", "title": title, "body": title,
        "origin": "explicit_user_statement", "sources": [{"record_id": event}], **extra,
    })
    assert result["ok"], result
    return result["data"]["record_id"]


def states(core):
    return [r for r in core.index.list_records(kind="memory") if r["record_type"] == "state"]


def test_dedup_uses_source_identity_beyond_recent_50(setup, monkeypatch):
    core, owner, _, ctx = setup
    monkeypatch.setattr("ai_memory.core.utc_now_iso", lambda: "2026-01-01T00:00:00Z")
    session, event = capture(core, owner, ctx, "I am trying Go this weekend.")
    original = memory(core, owner, ctx, event, valid_until="2026-11-29")
    monkeypatch.setattr("ai_memory.core.utc_now_iso", lambda: "2026-02-01T00:00:00Z")
    _, other = capture(core, owner, ctx, "Unrelated project information.")
    for n in range(51):
        memory(core, owner, ctx, other, type="fact", title=f"Unrelated fact {n}")
    assert original not in [r["id"] for r in core.index.list_records(kind="memory")[:50]]
    end = call(core, owner, ctx, "end_session", {"session_id": session})
    worker = BackgroundWorker(core)
    assert worker.run_once()[0]["status"] == "completed"
    core.index.update_job_status(end["data"]["consolidation_job_id"], "pending")
    assert worker.run_once()[0]["status"] == "completed"
    assert [r["id"] for r in states(core)] == [original]
    assert states(core)[0]["metadata"]["valid_until"] == "2026-11-29"


@pytest.mark.parametrize("existing_type", ["fact", "summary"])
def test_other_claim_or_summary_does_not_suppress_state(setup, existing_type):
    core, owner, _, ctx = setup
    session, event = capture(core, owner, ctx, "My project is HarborCLI and I am trying Go this weekend.")
    memory(core, owner, ctx, event, type=existing_type, title="Project is HarborCLI")
    call(core, owner, ctx, "end_session", {"session_id": session})
    assert BackgroundWorker(core).run_once()[0]["status"] == "completed"
    assert len(states(core)) == 1
    assert "Go" in states(core)[0]["body"]


def test_multiple_experiments_in_one_event_are_independent(setup):
    core, owner, _, ctx = setup
    session, event = capture(core, owner, ctx, "I am trying Go and I am evaluating Rust this weekend.")
    memory(core, owner, ctx, event, title="Go experiment")
    call(core, owner, ctx, "end_session", {"session_id": session})
    assert BackgroundWorker(core).run_once()[0]["status"] == "completed"
    assert len(states(core)) == 2
    assert sum("Rust" in m["body"] for m in states(core)) == 1


def test_failed_summary_is_visible_and_recovers_without_duplicates(setup, monkeypatch):
    core, owner, _, ctx = setup
    session, _ = capture(core, owner, ctx, "Synthetic source needing a handoff.")
    end = call(core, owner, ctx, "end_session", {"session_id": session})
    dispatch = core.dispatch
    def reject_summary(**kwargs):
        if kwargs.get("operation") == "create_memory" and kwargs.get("payload", {}).get("type") == "summary":
            return {"ok": False, "error": {"code": "validation_failed", "message": "Injected rejection"}}
        return dispatch(**kwargs)
    monkeypatch.setattr(core, "dispatch", reject_summary)
    worker = BackgroundWorker(core)
    failed = worker.run_once()[0]
    assert failed["status"] == "retry_wait"
    assert "validation_failed" in failed["error"]
    assert core.index.get_record(session)["metadata"]["handoff_summary_id"] is None
    monkeypatch.setattr(core, "dispatch", dispatch)
    success = worker.run_once()[0]
    assert success["status"] == "completed"
    record = core.index.get_record(session)
    assert record["metadata"]["handoff_summary_id"]
    assert record["metadata"]["processing_checkpoint"] == 1
    core.index.update_job_status(end["data"]["consolidation_job_id"], "pending")
    assert worker.run_once()[0]["status"] == "completed"
    assert len([m for m in core.index.list_records(kind="memory") if m["record_type"] == "summary"]) == 1
