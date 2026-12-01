"""Regression tests for answer-time claim currency (superseded / expired)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ai_memory.config import MemoryConfig
from ai_memory.core import MemoryCore

REPO = Path(__file__).resolve().parents[1]


class _H:
    def __init__(self, tmp_path: Path) -> None:
        self.core = MemoryCore(MemoryConfig(data_root=tmp_path / "home", repo_root=REPO))
        self.owner, _ = self.core.access.create_token(label="t", allowed_scopes=["*"], can_write=True)
        self.n = 0
        self.ctx = self.call("open_context", {"purpose": "test"})["context_id"]

    def call(self, op: str, payload: dict, mutate: bool = False) -> dict:
        self.n += 1
        resp = self.core.dispatch(
            client=self.owner,
            operation=op,
            payload=payload,
            context_id=getattr(self, "ctx", None),
            idempotency_key=f"k{self.n}" if mutate else None,
        )
        assert resp["ok"], resp
        return resp["data"]

    def events(self, texts: list[str]) -> list[str]:
        ses = self.call(
            "start_session",
            {"source_application": "test", "capture_coverage": "partial_events", "scope_id": "personal"},
            mutate=True,
        )["session_id"]
        return self.call(
            "append_events", {"session_id": ses, "events": [{"speaker": "user", "content": t} for t in texts]}, mutate=True
        )["accepted_ids"]

    def memory(self, evt: str, mtype: str, title: str, body: str, **extra) -> str:
        payload = {"type": mtype, "scope_id": "personal", "title": title, "body": body,
                   "origin": "explicit_user_statement", "sources": [{"record_id": evt}], **extra}
        return self.call("create_memory", payload, mutate=True)["record_id"]

    def cited(self, query: str, **extra) -> list[str]:
        ans = self.call("answer_memory", {"query": query, **extra})
        return [c["record_id"] for c in ans["citations"]]


@pytest.fixture()
def h(tmp_path):
    harness = _H(tmp_path)
    yield harness
    harness.core.close()


def test_superseded_memory_is_not_served_but_history_mode_still_finds_it(h):
    e_old, e_new = h.events(["Billing database is MySQL.", "Billing database is PostgreSQL now."])
    old = h.memory(e_old, "fact", "Billing database", "The primary database for the billing service is MySQL.")
    new = h.memory(e_new, "fact", "Billing database (current)", "The primary database for the billing service is PostgreSQL.")
    h.call("update_memory", {"record_id": old, "expected_revision": 1, "changes": {"status": "superseded"},
                             "reason": "Migrated", "source_ids": [e_new]}, mutate=True)

    q = "What is the primary database for the billing service?"
    current = h.cited(q)
    assert new in current and old not in current

    history = h.cited(q, include_history=True)
    assert old in history and new in history


def test_expired_state_is_not_served_as_current(h):
    (evt,) = h.events(["Trying Rust for the side project."])
    expired = h.memory(evt, "state", "Rust trial", "Trying Rust for the side project.",
                       valid_from="2020-01-01", valid_until="2020-01-07")
    open_ended = h.memory(evt, "state", "Rust trial (ongoing)", "Trying Rust for the side project, no end date.")

    current = h.cited("Is the user trying Rust?")
    assert expired not in current and open_ended in current
    assert expired in h.cited("Is the user trying Rust?", include_history=True)


def test_include_history_must_be_boolean(h):
    resp = h.core.dispatch(client=h.owner, operation="answer_memory", context_id=h.ctx,
                           payload={"query": "anything", "include_history": "yes"})
    assert not resp["ok"] and resp["error"]["code"] == "validation_failed"
