"""Tests for WP5 portable LSTM skill package and manifest sync helper."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from ai_memory.config import MemoryConfig
from ai_memory.core import MemoryCore
from ai_memory.worker import BackgroundWorker

REPO = Path(__file__).resolve().parents[1]
SKILL_DIR = REPO / "skills" / "mnemo"


def _load_sync_helper():
    spec = importlib.util.spec_from_file_location("sync_manifest", SKILL_DIR / "scripts" / "sync_manifest.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules["sync_manifest"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_skill_package_structure_and_guardrails():
    required = [
        SKILL_DIR / "SKILL.md",
        SKILL_DIR / "references" / "file-layout.md",
        SKILL_DIR / "references" / "capture-and-update.md",
        SKILL_DIR / "references" / "sync-and-recovery.md",
        SKILL_DIR / "references" / "client-setup.md",
        SKILL_DIR / "templates" / "cell_state.md",
        SKILL_DIR / "templates" / "hidden_state.md",
        SKILL_DIR / "templates" / "monthly_log.md",
        SKILL_DIR / "templates" / "plan.md",
        SKILL_DIR / "templates" / "forget_gate.md",
        SKILL_DIR / "scripts" / "sync_manifest.py",
    ]
    for path in required:
        assert path.is_file(), f"Missing skill asset: {path}"

    skill_md = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "name: mnemo" in skill_md
    assert 'sync_mode: "manual"' in skill_md
    assert "Draft proposal" in skill_md
    assert "NEVER scan ~" in skill_md or "never scan" in skill_md.lower()
    assert "sync_document" in skill_md


def test_skill_manifest_sync_changed_only_retry_conflict_and_no_auto_delete(tmp_path: Path):
    helper = _load_sync_helper()
    config = MemoryConfig(data_root=tmp_path / "memory-home", repo_root=REPO)
    core = MemoryCore(config)
    try:
        personal, _ = core.access.create_token(label="personal", allowed_scopes=["shared", "personal"], can_write=True)
        ctx_id = core.dispatch(client=personal, operation="open_context", payload={"purpose": "skill sync"})["data"]["context_id"]

        domain_dir = tmp_path / "local-memory" / "fitness"
        (domain_dir / "state").mkdir(parents=True)
        (domain_dir / "plans").mkdir(parents=True)
        (domain_dir / "logs").mkdir(parents=True)
        (domain_dir / "state" / "cell_state.md").write_text("# Cell\nKnee constraint.\n", encoding="utf-8")
        (domain_dir / "plans" / "training.md").write_text("# Plan\n## Draft Proposals\n- Try hills\n", encoding="utf-8")

        # Symlink outside root is ignored/refused
        outside = tmp_path / "outside.md"
        outside.write_text("DO_NOT_UPLOAD", encoding="utf-8")
        try:
            (domain_dir / "state" / "escape.md").symlink_to(outside)
        except OSError:
            # Windows without symlink privilege: the rest of the sync contract is still checked;
            # symlink refusal is covered wherever links can be created (Linux CI, host deploy).
            pass

        sent_calls: list[tuple[str, str]] = []

        def sync_fn(idem_key: str, payload: dict) -> dict:
            sent_calls.append((idem_key, payload["source_key"]))
            return core.dispatch(
                client=personal,
                operation="sync_document",
                context_id=ctx_id,
                idempotency_key=idem_key,
                payload=payload,
            )

        # 1. Initial sync uploads both files, ignores symlink
        r1 = helper.sync_changed_files(domain_dir=domain_dir, domain="fitness", scope_id="personal", sync_fn=sync_fn)
        assert len(sent_calls) == 2
        assert all(item["status"] == "created" for item in r1["results"])
        assert "DO_NOT_UPLOAD" not in json.dumps(r1)
        manifest_text = (domain_dir / ".ai-memory-sync.json").read_text(encoding="utf-8")
        assert "aim_" not in manifest_text

        # 2. Second sync with no changes sends ZERO remote calls
        sent_calls.clear()
        r2 = helper.sync_changed_files(domain_dir=domain_dir, domain="fitness", scope_id="personal", sync_fn=sync_fn)
        assert sent_calls == []
        assert all(item["status"] == "unchanged" for item in r2["results"])

        # 3. Modify ONE file + simulate network failure, then idempotent retry with same key
        (domain_dir / "plans" / "training.md").write_text("# Plan\n## Accepted Plan\n- Run 3x/week\n", encoding="utf-8")
        # First run worker so remote doc rev is 2 (matching real extraction lifecycle)
        BackgroundWorker(core).run_once()
        # Update manifest rev to current rev 2 to simulate synced post-extraction state
        m = helper.load_manifest(domain_dir, domain="fitness", scope_id="personal")
        doc_training = m["files"]["fitness/plans/training.md"]["document_id"]
        m["files"]["fitness/plans/training.md"]["revision"] = core.index.get_record(doc_training)["revision"]
        helper.save_manifest(domain_dir, m)

        failed_keys: list[str] = []

        def flaky_sync(idem_key: str, payload: dict) -> dict:
            failed_keys.append(idem_key)
            raise ConnectionError("MCP host offline")

        r_fail = helper.sync_changed_files(domain_dir=domain_dir, domain="fitness", scope_id="personal", sync_fn=flaky_sync)
        err_items = [x for x in r_fail["results"] if x["status"] == "error"]
        assert len(err_items) == 1
        assert err_items[0]["retryable"] is True

        # Retry succeeds with the EXACT same idempotency_key
        sent_calls.clear()
        r_retry = helper.sync_changed_files(domain_dir=domain_dir, domain="fitness", scope_id="personal", sync_fn=sync_fn)
        assert len(sent_calls) == 1
        assert sent_calls[0][0] == failed_keys[0]
        upd_item = [x for x in r_retry["results"] if x["source_key"] == "fitness/plans/training.md"][0]
        assert upd_item["status"] == "updated"

        # 4. Stale manifest revision triggers conflict instead of silent overwrite
        m2 = helper.load_manifest(domain_dir, domain="fitness", scope_id="personal")
        m2["files"]["fitness/plans/training.md"]["revision"] = 1
        helper.save_manifest(domain_dir, m2)
        (domain_dir / "plans" / "training.md").write_text("# Plan\nConflicting edit\n", encoding="utf-8")
        r_conf = helper.sync_changed_files(domain_dir=domain_dir, domain="fitness", scope_id="personal", sync_fn=sync_fn)
        conf_item = [x for x in r_conf["results"] if x["source_key"] == "fitness/plans/training.md"][0]
        assert conf_item["status"] == "conflict"
        assert conf_item["error_code"] == "document_revision_conflict"

        # 5. Local file deletion reports locally_deleted and NEVER deletes remote document
        (domain_dir / "state" / "cell_state.md").unlink()
        cell_doc_id = m2["files"]["fitness/state/cell_state.md"]["document_id"]
        r_del = helper.sync_changed_files(domain_dir=domain_dir, domain="fitness", scope_id="personal", sync_fn=sync_fn)
        assert any(d["source_key"] == "fitness/state/cell_state.md" for d in r_del["locally_deleted"])
        assert core.index.get_record(cell_doc_id) is not None  # still exists remotely!

        # 6. Silent scope change refused (fail closed)
        with pytest.raises(ValueError, match="Scope mismatch"):
            helper.sync_changed_files(domain_dir=domain_dir, domain="fitness", scope_id="shared", sync_fn=sync_fn)
    finally:
        core.close()
