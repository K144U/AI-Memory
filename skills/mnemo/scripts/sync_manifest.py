"""Pure-stdlib manifest, hashing, diffing, and sync_document payload builder for Mnemo (`skills/mnemo`).

Contains zero secrets or network calls. Strictly operates within a user-selected
`<memory_root>/<domain>/` directory; never scans outside the configured domain root
and never deletes remote documents automatically.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Callable

MANIFEST_FILENAME = ".ai-memory-sync.json"
ALLOWED_EXTENSIONS = frozenset({".md", ".markdown", ".txt"})


@dataclass(frozen=True)
class LocalFileSnapshot:
    source_key: str
    relative_path: str
    absolute_path: Path
    original_filename: str
    sha256: str
    size_bytes: int


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_manifest(domain_dir: Path, *, domain: str, scope_id: str, sync_mode: str = "manual") -> dict[str, Any]:
    """Load local `.ai-memory-sync.json` cache or return a clean empty structure."""
    path = domain_dir / MANIFEST_FILENAME
    if not path.is_file():
        return {
            "version": 1,
            "domain": domain,
            "scope_id": scope_id,
            "sync_mode": sync_mode,
            "files": {},
        }
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Manifest must be a JSON object")
    raw.setdefault("version", 1)
    raw.setdefault("domain", domain)
    raw.setdefault("scope_id", scope_id)
    raw.setdefault("sync_mode", sync_mode)
    raw.setdefault("files", {})
    return raw


def save_manifest(domain_dir: Path, manifest: dict[str, Any]) -> Path:
    """Atomically write `.ai-memory-sync.json` without any tokens or credentials."""
    sanitized = {
        "version": int(manifest.get("version", 1)),
        "domain": str(manifest.get("domain", "")),
        "scope_id": str(manifest.get("scope_id", "")),
        "sync_mode": str(manifest.get("sync_mode", "manual")),
        "files": dict(manifest.get("files") or {}),
    }
    target = domain_dir / MANIFEST_FILENAME
    tmp = domain_dir / f".{MANIFEST_FILENAME}.tmp"
    tmp.write_text(json.dumps(sanitized, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def scan_domain_files(
    domain_dir: Path,
    *,
    domain: str,
    selected_relative_paths: list[str] | None = None,
) -> list[LocalFileSnapshot]:
    """
    Scan ONLY inside the explicitly configured `<memory_root>/<domain>/` folder.
    Rejects symlinks, hidden files/directories, `.ai-memory-sync.json`, and path escapes.
    """
    root = domain_dir.resolve()
    if not root.is_dir():
        raise ValueError(f"Domain directory does not exist: {root}")

    if selected_relative_paths is not None:
        candidates: list[Path] = []
        for rel in selected_relative_paths:
            if "\\" in rel or rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"Unsafe relative path: {rel}")
            cand = (root / rel).resolve()
            if not cand.is_relative_to(root):
                raise ValueError(f"Path escapes configured domain root: {rel}")
            if cand.is_symlink() or not cand.is_file():
                continue
            candidates.append(cand)
    else:
        candidates = sorted(root.rglob("*"))

    snapshots: list[LocalFileSnapshot] = []
    for path in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            continue
        rel = resolved.relative_to(root)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if rel.name == MANIFEST_FILENAME:
            continue
        if resolved.suffix.lower() not in ALLOWED_EXTENSIONS:
            continue
        raw_bytes = resolved.read_bytes()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        rel_posix = rel.as_posix()
        source_key = f"{domain.strip().strip('/')}/{rel_posix}"
        snapshots.append(
            LocalFileSnapshot(
                source_key=source_key,
                relative_path=rel_posix,
                absolute_path=resolved,
                original_filename=resolved.name,
                sha256=digest,
                size_bytes=len(raw_bytes),
            )
        )
    return snapshots


def plan_sync_diff(
    snapshots: list[LocalFileSnapshot],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """Compute changed, unchanged, and locally deleted files (never auto-deletes remote docs)."""
    manifest_files = manifest.get("files") or {}
    changed: list[LocalFileSnapshot] = []
    unchanged: list[LocalFileSnapshot] = []
    present_keys: set[str] = set()

    for snap in snapshots:
        present_keys.add(snap.source_key)
        entry = manifest_files.get(snap.source_key)
        if isinstance(entry, dict) and entry.get("sha256") == snap.sha256:
            unchanged.append(snap)
        else:
            changed.append(snap)

    locally_deleted: list[dict[str, Any]] = []
    for key, entry in sorted(manifest_files.items()):
        if key not in present_keys:
            locally_deleted.append(
                {
                    "source_key": key,
                    "document_id": entry.get("document_id") if isinstance(entry, dict) else None,
                    "revision": entry.get("revision") if isinstance(entry, dict) else None,
                    "note": "Local file removed or renamed; remote document NOT deleted automatically.",
                }
            )

    return {
        "changed": changed,
        "unchanged": unchanged,
        "locally_deleted": locally_deleted,
    }


def build_sync_document_payload(
    snap: LocalFileSnapshot,
    *,
    scope_id: str,
    domain: str,
    manifest: dict[str, Any],
    folder: str | None = None,
    project_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build deterministic `(idempotency_key, payload)` for MCP `sync_document`."""
    raw_bytes = snap.absolute_path.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    idempotency_key = f"sync:{snap.source_key}:{actual_sha}"
    prior = (manifest.get("files") or {}).get(snap.source_key)

    payload: dict[str, Any] = {
        "scope_id": scope_id,
        "project_id": project_id,
        "source_key": snap.source_key,
        "original_filename": snap.original_filename,
        "title": f"{domain} — {snap.relative_path}",
        "media_type": "text/markdown" if snap.absolute_path.suffix.lower() in (".md", ".markdown") else "text/plain",
        "sha256": actual_sha,
        "content_base64": base64.b64encode(raw_bytes).decode("ascii"),
    }
    if folder:
        payload["folder"] = folder
    if isinstance(prior, dict) and isinstance(prior.get("revision"), int):
        payload["mode"] = "if_match_revision"
        payload["if_match_revision"] = prior["revision"]
    else:
        payload["mode"] = "create_or_update"
    return idempotency_key, payload


def sync_changed_files(
    *,
    domain_dir: Path,
    domain: str,
    scope_id: str,
    sync_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    selected_relative_paths: list[str] | None = None,
    folder: str | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """
    Sync only changed files via `sync_fn(idempotency_key, payload) -> envelope`.
    Updates `.ai-memory-sync.json` from server receipts on success; never overwrites on conflict
    and never auto-deletes remote documents.
    """
    manifest = load_manifest(domain_dir, domain=domain, scope_id=scope_id)
    if manifest.get("scope_id") and manifest["scope_id"] != scope_id:
        raise ValueError(
            f"Scope mismatch: manifest is bound to '{manifest['scope_id']}', refusing silent change to '{scope_id}'"
        )

    snapshots = scan_domain_files(domain_dir, domain=domain, selected_relative_paths=selected_relative_paths)
    diff = plan_sync_diff(snapshots, manifest)

    results: list[dict[str, Any]] = []
    for snap in diff["unchanged"]:
        entry = manifest["files"][snap.source_key]
        results.append(
            {
                "source_key": snap.source_key,
                "status": "unchanged",
                "document_id": entry.get("document_id"),
                "revision": entry.get("revision"),
            }
        )

    for snap in diff["changed"]:
        idem_key, payload = build_sync_document_payload(
            snap,
            scope_id=scope_id,
            domain=domain,
            manifest=manifest,
            folder=folder,
            project_id=project_id,
        )
        try:
            env = sync_fn(idem_key, payload)
        except Exception as exc:
            results.append(
                {
                    "source_key": snap.source_key,
                    "status": "error",
                    "retryable": True,
                    "idempotency_key": idem_key,
                    "error": f"Sync transport error ({type(exc).__name__})",
                }
            )
            continue

        if env.get("ok"):
            data = env["data"]
            manifest["files"][snap.source_key] = {
                "sha256": data["checksum_sha256"],
                "document_id": data["document_id"],
                "revision": data["revision"],
                "extraction_status": data.get("extraction_status", "pending"),
                "last_synced_at": _utc_now_iso(),
            }
            results.append(
                {
                    "source_key": snap.source_key,
                    "status": data.get("action", "synced"),
                    "document_id": data["document_id"],
                    "revision": data["revision"],
                    "extraction_status": data.get("extraction_status"),
                }
            )
        else:
            err = env.get("error") or {}
            results.append(
                {
                    "source_key": snap.source_key,
                    "status": "conflict" if err.get("code") == "document_revision_conflict" else "error",
                    "error_code": err.get("code"),
                    "message": err.get("message"),
                    "details": err.get("details"),
                    "idempotency_key": idem_key,
                }
            )

    save_manifest(domain_dir, manifest)
    return {
        "domain": domain,
        "scope_id": scope_id,
        "results": results,
        "locally_deleted": diff["locally_deleted"],
    }
