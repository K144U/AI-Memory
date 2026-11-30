"""Test an immutable bundle, snapshot data, activate/recover a user service."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request


def run(*args, check=True, **kwargs):
    proc = subprocess.run([str(a) for a in args], capture_output=True, text=True, **kwargs)
    if check and proc.returncode:
        raise RuntimeError(f"Command failed ({args[0]}): {proc.stderr[-2000:]} {proc.stdout[-3000:]}")
    return proc


def safe_path(value):
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(value)) or ".." in Path(value).parts:
        raise ValueError("Use simple absolute host paths")
    return Path(value).resolve()


def switch_link(link, target):
    pending = link.with_name(".current-next")
    pending.unlink(missing_ok=True)
    pending.symlink_to(target, target_is_directory=True)
    os.replace(pending, link)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", required=True, type=safe_path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--python", required=True, type=Path)
    parser.add_argument("--prefix", required=True, type=safe_path)
    parser.add_argument("--data-root", required=True, type=safe_path)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    # Keep the venv executable path: resolving its symlink selects system Python.
    safe_path(args.python)
    os.umask(0o077)
    digest = hashlib.sha256(args.bundle.read_bytes()).hexdigest()
    if digest != args.sha256:
        raise ValueError("Uploaded bundle checksum mismatch")
    args.prefix.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (args.prefix / "deployment.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        deploy(args, digest)


def deploy(args, digest):
    releases = args.prefix / "releases"
    releases.mkdir(exist_ok=True)
    release = releases / digest[:20]
    if release.exists():
        if (release / ".bundle-sha256").read_text() != digest:
            raise ValueError("Release identity collision")
    else:
        with tempfile.TemporaryDirectory(prefix="candidate-", dir=releases) as tmp:
            stage = Path(tmp) / "release"
            stage.mkdir()
            with tarfile.open(args.bundle) as archive:
                for member in archive.getmembers():
                    if member.issym() or member.islnk() or member.isdev():
                        raise ValueError("Links/devices are not allowed in release bundles")
                archive.extractall(stage, filter="data")
            (stage / ".bundle-sha256").write_text(digest)
            os.replace(stage, release)
    env = os.environ.copy()
    env.update(PYTHONPATH=str(release / "src"), PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    requirements = tomllib.loads((release / "pyproject.toml").read_text())["project"]["dependencies"]
    run(args.python, "-m", "pip", "install", "--disable-pip-version-check", *requirements)
    deps = run(args.python, "-m", "pip", "check")
    with tempfile.TemporaryDirectory(prefix="ai-memory-deploy-tests-") as tmp:
        tests = run(args.python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp", tmp + "/tests", cwd=release, env=env)
    result = {"release": str(release), "sha256": digest, "tests": tests.stdout, "dependencies": deps.stdout}
    if args.check_only:
        result["check_only"] = True
        print(json.dumps(result))
        return
    # Use only this account's persistent user manager; never weaken SSH or sudo policy.
    run("loginctl", "enable-linger", os.environ["USER"])
    current = args.prefix / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError("Refusing to replace a non-symlink current path")
    previous = current.resolve() if current.is_symlink() else None
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "ai-memory.service"
    old_unit = unit.read_text() if unit.exists() else None
    if old_unit and "# Managed by portable-ai-memory" not in old_unit:
        raise ValueError("An unmanaged memory unit exists; preserve it")
    was_active = run("systemctl", "--user", "is-active", "ai-memory.service", check=False).returncode == 0
    was_enabled = run("systemctl", "--user", "is-enabled", "ai-memory.service", check=False).returncode == 0
    backup_unit = unit_dir / "ai-memory-backup.service"
    backup_timer = unit_dir / "ai-memory-backup.timer"
    old_backups = {p: p.read_text() if p.exists() else None for p in [backup_unit, backup_timer]}
    timer_was_active = run("systemctl", "--user", "is-active", "ai-memory-backup.timer", check=False).returncode == 0
    timer_was_enabled = run("systemctl", "--user", "is-enabled", "ai-memory-backup.timer", check=False).returncode == 0
    if was_active:
        run("systemctl", "--user", "stop", "ai-memory.service")
    sys.path.insert(0, str(release / "scripts"))
    from backup_memory import backup
    backup_dir = args.prefix / "backups"
    try:
        before = backup(args.data_root, backup_dir)
        switch_link(current, release)
        unit.write_text(f'''# Managed by portable-ai-memory
[Unit]
Description=Portable AI Memory Service
After=network.target
[Service]
Type=simple
WorkingDirectory={current}
Environment=PYTHONPATH={current}/src
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=AI_MEMORY_HOME={args.data_root}
ExecStart={args.python} -m ai_memory.cli --data-root {args.data_root} serve --host 127.0.0.1 --port 8765
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true
TimeoutStopSec=15
[Install]
WantedBy=default.target
''')
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "enable", "ai-memory.service")
        run("systemctl", "--user", "restart", "ai-memory.service")
        for _ in range(60):
            try:
                with urllib.request.urlopen("http://127.0.0.1:8765/health", timeout=2) as response:
                    health = json.load(response)
                if health["status"] == "ok" and not health["repair_required_mutations"]:
                    break
            except Exception:
                pass
            time.sleep(0.25)
        else:
            raise RuntimeError("Service did not pass its readiness check")
        # Provision profiles without writing plaintext credentials to stdout, repo or vault.
        sys.path.insert(0, str(release / "src"))
        from ai_memory.config import MemoryConfig
        from ai_memory.core import MemoryCore
        core = MemoryCore(MemoryConfig(data_root=args.data_root, repo_root=release))
        profiles = Path.home() / ".config/ai-memory/clients"
        profiles.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            for profile, scopes in {"owner": ["*"], "work": ["work", "shared"], "personal": ["personal", "shared"]}.items():
                token_path = profiles / (profile + ".token")
                if token_path.exists():
                    core.access.authenticate(token_path.read_text().strip())
                    continue
                _, token = core.access.create_token(label="ssh-" + profile, allowed_scopes=scopes, can_forget=False)
                token_path.write_text(token + "\n")
                token_path.chmod(0o600)
        finally:
            core.close()
        for path in [backup_unit, backup_timer]:
            if path.exists() and "# Managed by portable-ai-memory" not in path.read_text():
                raise ValueError("Preserve unmanaged backup units")
        backup_unit.write_text(f'''# Managed by portable-ai-memory
[Unit]
Description=Snapshot portable memory canonical data and SQLite
[Service]
Type=oneshot
UMask=0077
ExecStart={args.python} {current}/scripts/backup_memory.py --data-root {args.data_root} --destination {backup_dir}
''')
        backup_timer.write_text('''# Managed by portable-ai-memory
[Unit]
Description=Daily local memory backup
[Timer]
OnCalendar=daily
Persistent=true
[Install]
WantedBy=timers.target
''')
        run("systemctl", "--user", "daemon-reload")
        run("systemctl", "--user", "enable", "--now", "ai-memory-backup.timer")
        after = backup(args.data_root, backup_dir)
        # Validate actual restore and SQLite readability away from live data.
        with tempfile.TemporaryDirectory(prefix="ai-memory-restore-") as tmp:
            restored = Path(tmp) / "data"
            restored.mkdir()
            with tarfile.open(after) as archive:
                archive.extractall(restored, filter="data")
            db = restored / "runtime/memory.sqlite3"
            if db.exists():
                with sqlite3.connect(db) as conn:
                    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise RuntimeError("Restored SQLite integrity check failed")
            restored_core = MemoryCore(MemoryConfig(data_root=restored, repo_root=release))
            try:
                if restored_core.health()["repair_required_mutations"]:
                    raise RuntimeError("Restored core requires mutation repair")
            finally:
                restored_core.close()
        result.update(service="ai-memory.service", health=health, pre_deploy_backup=str(before),
                      backup=str(after), backup_sha256=hashlib.sha256(after.read_bytes()).hexdigest(),
                      restore_verified=True, previous_release=str(previous) if previous else None,
                      startup_enabled=True, linger=True, profiles=["owner", "work", "personal"])
        (args.prefix / "last-deployment.json").write_text(json.dumps(result, indent=2))
        print(json.dumps(result))
    except Exception:
        run("systemctl", "--user", "stop", "ai-memory.service", check=False)
        if not was_enabled:
            run("systemctl", "--user", "disable", "ai-memory.service", check=False)
        if not timer_was_active:
            run("systemctl", "--user", "stop", "ai-memory-backup.timer", check=False)
        if not timer_was_enabled:
            run("systemctl", "--user", "disable", "ai-memory-backup.timer", check=False)
        for path, content in old_backups.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(content)
        if previous:
            switch_link(current, previous)
        else:
            current.unlink(missing_ok=True)
        if old_unit:
            unit.write_text(old_unit)
        else:
            unit.unlink(missing_ok=True)
        run("systemctl", "--user", "daemon-reload", check=False)
        if was_active:
            run("systemctl", "--user", "start", "ai-memory.service", check=False)
        if timer_was_active:
            run("systemctl", "--user", "start", "ai-memory-backup.timer", check=False)
        raise


if __name__ == "__main__":
    main()
