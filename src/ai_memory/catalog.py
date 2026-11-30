"""Deterministic memory catalog projections, ranking, keyset cursors, and byte-budget serialization."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .frontmatter import content_hash, parse_markdown
from .ids import canonical_json_bytes, utc_now

CATALOG_VERSION = 1
CATALOG_SCHEMA_VERSION = "1"
EXCERPT_VERSION = "1"
BOOTSTRAP_VERSION = 2

DESCRIPTION_MAX_CHARS = 240
CURRENT_FOCUS_DESC_MAX_CHARS = 160
CURRENT_FOCUS_MAX_ITEMS = 3
COMPACT_OPEN_CONTEXT_MAX_BYTES = 8_000
COMPACT_CATALOG_PAGE_LIMIT = 8
DEFAULT_OPEN_CONTEXT_MAX_BYTES = 16_000
HARD_OPEN_CONTEXT_MAX_BYTES = 24_000
DEFAULT_CATALOG_PAGE_LIMIT = 30
MAX_CATALOG_PAGE_LIMIT = 50
DEFAULT_BATCH_READ_MAX_IDS = 10
DEFAULT_BATCH_READ_TOTAL_CHARS = 32_768
DEFAULT_BATCH_READ_PER_RECORD_CHARS = 8_192
MAX_QUERY_CHARS = 500
MAX_FILTER_ITEMS = 20
MAX_TAGS_PER_ENTRY = 12
MAX_RELATIONS_PER_ENTRY = 8

# Query relevance scoring weights (Section 11.4, configurable constants)
SCORE_WEIGHT_TEXT = 0.50
SCORE_WEIGHT_PROJECT = 0.20
SCORE_WEIGHT_KIND_STATUS = 0.15
SCORE_WEIGHT_FRESHNESS = 0.10
SCORE_WEIGHT_RELATIONSHIP = 0.05

# Conservative freshness half-lives in days by record type
FRESHNESS_HALF_LIFE_DAYS: dict[str, float] = {
    "state": 30.0,
    "session": 30.0,
    "task": 60.0,
    "summary": 90.0,
    "project": 180.0,
    "decision": 365.0,
    "fact": 365.0,
    "preference": 365.0,
    "lesson": 365.0,
    "document": 180.0,
    "note": 180.0,
}

# Key-record caps for open_context (Section 8.1)
KEY_CAP_STATES = 5
KEY_CAP_DECISIONS = 5
KEY_CAP_TASKS = 20
KEY_CAP_PROJECTS = 10

_TASK_PRIORITY_RANK: dict[str, int] = {
    "urgent": 0,
    "high": 1,
    "normal": 2,
    "low": 3,
}

_TASK_STATUS_RANK: dict[str, int] = {
    "blocked": 0,
    "in_progress": 1,
    "next": 2,
    "inbox": 3,
    "done": 4,
    "cancelled": 5,
}

_EXCLUDED_SYSTEM_FILENAMES = frozenset(
    {"INDEX.md", "TASKS.md", "TODAY.md", "SUMMARY.md", "START-HERE.md", "PROFILE.md"}
)

_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")
_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    kind: str
    type: str
    scope_id: str
    title: str
    status: str
    updated_at: str
    revision: int = 1
    project_id: str | None = None
    short_description: str = ""
    description_truncated: bool = False
    tags: list[str] = field(default_factory=list)
    relations: list[dict[str, str]] = field(default_factory=list)
    folder: str | None = None
    path: str | None = None
    due_date: str | None = None
    scheduled_date: str | None = None
    priority: str | None = None
    archived: bool = False
    score: float | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "type": self.type,
            "scope_id": self.scope_id,
            "title": self.title,
            "status": self.status,
            "revision": self.revision,
            "updated_at": self.updated_at,
        }
        if self.project_id:
            out["project_id"] = self.project_id
        if self.short_description:
            out["short_description"] = self.short_description
            if self.description_truncated:
                out["description_truncated"] = True
        if self.tags:
            out["tags"] = self.tags
        if self.relations:
            out["relations"] = self.relations
        if self.folder:
            out["folder"] = self.folder
        if self.path:
            out["path"] = self.path
        if self.due_date:
            out["due_date"] = self.due_date
        if self.scheduled_date:
            out["scheduled_date"] = self.scheduled_date
        if self.priority and self.kind == "task":
            out["priority"] = self.priority
        if self.archived:
            out["archived"] = True
        if self.score is not None:
            out["score"] = round(self.score, 4)
        return out


@dataclass(frozen=True)
class CatalogCounts:
    memories: int = 0
    tasks_open: int = 0
    tasks_done: int = 0
    projects: int = 0
    documents: int = 0
    sessions: int = 0
    notes: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "memories": self.memories,
            "tasks_open": self.tasks_open,
            "tasks_done": self.tasks_done,
            "projects": self.projects,
            "documents": self.documents,
            "sessions": self.sessions,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class CatalogDiagnostics:
    operation: str
    elapsed_ms: float
    candidate_count: int
    permitted_candidate_count: int
    returned_count: int
    response_bytes: int
    truncated: bool
    cursor_present: bool
    detail_level: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "operation": self.operation,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "candidate_count": self.candidate_count,
            "permitted_candidate_count": self.permitted_candidate_count,
            "returned_count": self.returned_count,
            "response_bytes": self.response_bytes,
            "truncated": self.truncated,
            "cursor_present": self.cursor_present,
        }
        if self.detail_level is not None:
            out["detail_level"] = self.detail_level
        return out


def truncate_unicode(text: str, max_chars: int = DESCRIPTION_MAX_CHARS) -> tuple[str, bool]:
    """Deterministically truncate text at Unicode code-point boundaries with '...' indicator."""
    if max_chars <= 0:
        return "", bool(text)
    if len(text) <= max_chars:
        return text, False
    if max_chars <= 3:
        return text[:max_chars], True
    cut = text[: max_chars - 3].rstrip()
    return f"{cut}...", True


def extract_short_description(
    body: str,
    *,
    kind: str = "memory",
    metadata: dict[str, Any] | None = None,
    max_chars: int = DESCRIPTION_MAX_CHARS,
) -> tuple[str, bool]:
    """
    Pure, deterministic, local short-description extractor (Section 7).
    Strips frontmatter, HTML comments, fenced code blocks, headings, and boilerplate blockquotes.
    """
    try:
        meta = metadata or {}
        if kind == "document":
            summary = meta.get("summary") or meta.get("excerpt")
            if isinstance(summary, str) and summary.strip():
                cleaned = _WHITESPACE_RE.sub(" ", summary).strip()
                return truncate_unicode(cleaned, max_chars)

        if not isinstance(body, str) or not body.strip():
            return "", False

        text = body.replace("\r\n", "\n")
        # Strip accidental leading frontmatter if passed raw
        if text.startswith("---\n"):
            try:
                _, text = parse_markdown(text)
            except Exception:
                pass

        text = _HTML_COMMENT_RE.sub("", text)
        text = _FENCED_CODE_RE.sub("", text)

        paragraphs: list[str] = []
        current: list[str] = []
        for raw_line in text.split("\n"):
            line = raw_line.strip()
            if not line:
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
                continue
            # Skip headings, horizontal rules, and generated boilerplate blockquotes
            if line.startswith("#") or line.startswith(">") or set(line) <= {"-", "*", "_"}:
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
                continue
            # For sessions, allow list highlights; strip leading bullet marker
            if line.startswith(("- ", "* ")):
                item = line[2:].strip()
                if item and not item.lower().startswith(("coverage:", "source application:")):
                    current.append(item)
                continue
            current.append(line)
        if current:
            paragraphs.append(" ".join(current))

        chosen = ""
        for para in paragraphs:
            norm = _WHITESPACE_RE.sub(" ", para).strip()
            if norm:
                chosen = norm
                break

        if not chosen:
            return "", False
        return truncate_unicode(chosen, max_chars)
    except Exception:
        return "", False


def extract_tags(metadata: dict[str, Any] | None) -> list[str]:
    """Extract a bounded, normalized list of string tags from record/note metadata."""
    if not isinstance(metadata, dict):
        return []
    raw_tags = metadata.get("tags")
    if isinstance(raw_tags, str):
        items = [t.strip() for t in raw_tags.split(",")]
    elif isinstance(raw_tags, list):
        items = [str(t).strip() for t in raw_tags if isinstance(t, (str, int, float))]
    else:
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        norm = item.lstrip("#").strip().lower()
        if norm and len(norm) <= 64 and norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
        if len(cleaned) >= MAX_TAGS_PER_ENTRY:
            break
    return cleaned


def extract_wikilinks(body: str, max_links: int = 20) -> list[str]:
    """Parse bounded normalized Obsidian wikilink targets from Markdown body."""
    if not isinstance(body, str) or "[[" not in body:
        return []
    links: list[str] = []
    seen: set[str] = set()
    for match in _WIKILINK_RE.finditer(body):
        target = match.group(1).strip()
        if target and len(target) <= 200 and target not in seen:
            seen.add(target)
            links.append(target)
        if len(links) >= max_links:
            break
    return links


def derive_relative_folder(vault_dir: Path, file_path: Path) -> str | None:
    """Return POSIX vault-relative parent folder (e.g. 'Shared/Knowledge') or None."""
    try:
        rel = file_path.resolve().relative_to(vault_dir.resolve())
        parent = rel.parent.as_posix()
        return None if parent in ("", ".") else parent
    except Exception:
        return None


def project_ordinary_note(
    *,
    vault_dir: Path,
    md_path: Path,
    area_folders: dict[str, str],
) -> dict[str, Any] | None:
    """
    Deterministically project an ordinary (non-managed) vault Markdown note.
    Returns None if the file is excluded (system, generated, symlink, managed record, or malformed).
    Reuses the area-folder -> scope policy and fails closed on invalid scope metadata.
    """
    try:
        resolved_root = vault_dir.resolve()
        if md_path.is_symlink():
            return None
        resolved_path = md_path.resolve()
        if not resolved_path.is_relative_to(resolved_root):
            return None
        rel = resolved_path.relative_to(resolved_root)
        parts = rel.parts
        if not parts:
            return None
        if any(p.startswith(".") for p in parts):
            return None
        if parts[0] == "System" or "Trash" in parts:
            return None
        if md_path.name in _EXCLUDED_SYSTEM_FILENAMES:
            return None
        if parts[0] not in area_folders:
            return None

        area_scope = area_folders[parts[0]]
        raw = md_path.read_text(encoding="utf-8")
        meta, body = parse_markdown(raw)

        # Managed records belong in the structured records table, not ordinary notes
        if isinstance(meta.get("id"), str) and meta.get("id"):
            return None
        if meta.get("type") in {"generated_view", "index", "profile"}:
            return None

        # Explicit scope_id in frontmatter overrides only if valid string; malformed fails closed
        raw_scope = meta.get("scope_id")
        if raw_scope is not None:
            if not isinstance(raw_scope, str) or not raw_scope.strip():
                return None
            scope_id = raw_scope.strip().strip("/").lower()
            # Never allow frontmatter to widen a private/work area note into 'shared' or another top-level area
            if scope_id != area_scope and not scope_id.startswith(area_scope + "/"):
                return None
        else:
            scope_id = area_scope

        # Title: frontmatter title -> first H1 -> filename stem
        title = ""
        if isinstance(meta.get("title"), str) and meta["title"].strip():
            title = meta["title"].strip()
        else:
            h1 = _H1_RE.search(body)
            title = h1.group(1).strip() if h1 else md_path.stem

        short_desc, _ = extract_short_description(body, kind="note", metadata=meta)
        tags = extract_tags(meta)
        links = extract_wikilinks(body)
        mtime = datetime.fromtimestamp(md_path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        folder = rel.parent.as_posix()
        project_id = str(meta["project_id"]).strip() if isinstance(meta.get("project_id"), str) and meta["project_id"].strip() else None

        return {
            "note_path": rel.as_posix(),
            "scope_id": scope_id,
            "project_id": project_id,
            "folder": None if folder in ("", ".") else folder,
            "title": title,
            "updated_at": mtime,
            "short_description": short_desc,
            "tags": tags,
            "links": links,
            "content_hash": content_hash(raw),
        }
    except Exception:
        return None


def baseline_rank_bucket(row: dict[str, Any]) -> int:
    """
    Deterministic baseline inventory bucket (Section 11.3):
      0: current state / current decision
      1: active tasks (blocked, in_progress, next, inbox)
      2: active projects
      3: recent summaries & lessons (current)
      4: other current facts / preferences / documents
      5: ordinary notes
      6: uncertain / disputed / done / cancelled records
      7: sessions & archived records
    """
    if row.get("archived"):
        return 7
    kind = row.get("kind", "")
    rtype = row.get("record_type") or row.get("type") or kind
    status = row.get("status", "current")

    if kind == "session":
        return 7
    if kind == "note":
        return 5
    if kind == "memory":
        if status == "current" and rtype in ("state", "decision"):
            return 0
        if status == "current" and rtype in ("summary", "lesson"):
            return 3
        if status == "current":
            return 4
        return 6
    if kind == "task":
        if status not in ("done", "cancelled"):
            return 1
        return 6
    if kind == "project":
        if status in ("active", "current", "in_progress"):
            return 2
        return 6
    if kind == "document":
        return 4 if status in ("ready", "current", "pending") else 6
    return 6


def task_urgency_sort_key(row: dict[str, Any], today: str) -> tuple[Any, ...]:
    """Sort active tasks: overdue first, then due soonest, blocked/in_progress, priority, recency, ID."""
    meta = row.get("metadata") or {}
    due = meta.get("due_date") or ""
    is_overdue = 0 if (due and due < today) else 1
    due_sort = due if due else "9999-99-99"
    status_rank = _TASK_STATUS_RANK.get(row.get("status", "inbox"), 9)
    prio_rank = _TASK_PRIORITY_RANK.get(meta.get("priority", "normal"), 2)
    return (is_overdue, due_sort, status_rank, prio_rank, _invert_iso_for_desc(row.get("updated_at", "")), row["id"])


def _invert_iso_for_desc(ts: str) -> str:
    # Simple lexicographical inversion for ASCII ISO timestamps
    return "".join(chr(127 - ord(c)) if ord(c) < 127 else c for c in ts)


def compute_freshness(updated_at: str, record_type: str, now: datetime | None = None) -> float:
    """Conservative exponential decay freshness in [0, 1]."""
    if not updated_at:
        return 0.0
    try:
        ref = now or utc_now()
        ts = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (ref - ts).total_seconds() / 86400.0)
        half_life = FRESHNESS_HALF_LIFE_DAYS.get(record_type, 180.0)
        return max(0.0, min(1.0, math.exp(-age_days / half_life)))
    except Exception:
        return 0.0


def score_query_candidate(
    *,
    text_relevance: float,
    record_project_id: str | None,
    requested_project_id: str | None,
    record_kind: str,
    record_status: str,
    requested_kinds: set[str] | None,
    requested_statuses: set[str] | None,
    updated_at: str,
    record_type: str,
    has_permitted_relation: bool,
    now: datetime | None = None,
) -> float:
    """Deterministic weighted query relevance score in [0, 1] (Section 11.4)."""
    norm_text = max(0.0, min(1.0, text_relevance))
    project_match = 1.0 if (requested_project_id and record_project_id == requested_project_id) else 0.0
    kind_status_match = 0.0
    if requested_kinds and record_kind in requested_kinds:
        kind_status_match += 0.5
    if requested_statuses and record_status in requested_statuses:
        kind_status_match += 0.5
    elif not requested_statuses and record_status in ("current", "in_progress", "blocked", "next", "active"):
        kind_status_match += 0.5
    freshness = compute_freshness(updated_at, record_type, now=now)
    rel_match = 1.0 if has_permitted_relation else 0.0
    return (
        SCORE_WEIGHT_TEXT * norm_text
        + SCORE_WEIGHT_PROJECT * project_match
        + SCORE_WEIGHT_KIND_STATUS * min(1.0, kind_status_match)
        + SCORE_WEIGHT_FRESHNESS * freshness
        + SCORE_WEIGHT_RELATIONSHIP * rel_match
    )


def compute_scope_hash(scopes: list[str]) -> str:
    norm = sorted(set(s.strip().lower() for s in scopes if s.strip()))
    return hashlib.sha256(canonical_json_bytes(norm)).hexdigest()[:24]


def compute_filter_hash(filters: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(filters)).hexdigest()[:24]


def serialized_utf8_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def fit_entries_to_budget(
    *,
    base_envelope: dict[str, Any],
    entries: list[dict[str, Any]],
    max_bytes: int,
    max_entries: int,
    entries_target: list[dict[str, Any]],
) -> tuple[int, bool]:
    """
    Append catalog entry dicts into `entries_target` (which is a list inside `base_envelope`)
    while respecting both `max_entries` and exact UTF-8 serialized `max_bytes`.
    If a single entry is too large because of its short_description, omits short_description first.
    Returns (final_serialized_bytes, truncated_by_budget).
    """
    truncated = False
    base_bytes = serialized_utf8_bytes(base_envelope)
    running_bytes = base_bytes

    for entry in entries:
        if len(entries_target) >= max_entries:
            truncated = True
            break
        candidate = dict(entry)
        entry_bytes = serialized_utf8_bytes(candidate) + (2 if entries_target else 0)
        if running_bytes + entry_bytes <= max_bytes:
            entries_target.append(candidate)
            running_bytes += entry_bytes
            continue

        # Try omitting short_description before dropping the entry (Section 11.5)
        if "short_description" in candidate:
            slim = {k: v for k, v in candidate.items() if k not in ("short_description", "description_truncated")}
            slim["description_truncated"] = True
            slim_bytes = serialized_utf8_bytes(slim) + (2 if entries_target else 0)
            if running_bytes + slim_bytes <= max_bytes:
                entries_target.append(slim)
                running_bytes += slim_bytes
                truncated = True
                continue

        truncated = True
        break

    final_bytes = serialized_utf8_bytes(base_envelope)
    return final_bytes, truncated
