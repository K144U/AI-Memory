"""Restore real application state from the deployment backup format."""
import importlib.util
from pathlib import Path
import sys
import tarfile

import pytest

from ai_memory.config import MemoryConfig
from ai_memory.core import MemoryCore
from test_contracts import setup, memory, REPO

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Host backup uses Linux flock")


def backup_module():
    spec = importlib.util.spec_from_file_location("memory_backup", REPO / "scripts/backup_memory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_live_wal_backup_restores_canonical_record_and_index(setup, tmp_path):
    core, owner, _, ctx = setup
    record_id, _ = memory(core, owner, ctx, title="Backup restore acceptance")
    original = core.index.get_record(record_id)
    archive = backup_module().backup(core.config.data_root, tmp_path / "backups")
    assert archive.stat().st_mode & 0o077 == 0
    restored = tmp_path / "restored"
    restored.mkdir()
    with tarfile.open(archive) as saved:
        assert "runtime/memory.sqlite3" in saved.getnames()
        assert not any(n.endswith("-wal") or n.endswith("write.lock") for n in saved.getnames())
        saved.extractall(restored, filter="data")
    other = MemoryCore(MemoryConfig(data_root=restored, repo_root=REPO))
    try:
        copy = other.index.get_record(record_id)
        # The Markdown serializer terminates the file with a newline; reconciliation
        # parses that terminator back into the cached body on a new data root.
        assert copy["body"].rstrip("\n") == original["body"].rstrip("\n")
        assert copy["revision"] == original["revision"]
        assert not other.health()["repair_required_mutations"]
    finally:
        other.close()
    assert core.index.get_record(record_id)["body"] == original["body"]


def test_backup_refuses_a_destination_inside_live_data(setup):
    core, _, _, _ = setup
    with pytest.raises(ValueError, match="outside"):
        backup_module().backup(core.config.data_root, core.config.data_root / "backups")
