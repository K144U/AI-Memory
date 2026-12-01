"""MCP JSON-RPC 2.0 adapter (supports Streamable HTTP and stdio) wrapping MemoryCore."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from .access import ClientIdentity
from .core import MemoryCore

MCP_PROTOCOL_VERSION = "2025-03-26"

SERVER_INSTRUCTIONS = (
    "Portable AI Memory Service. Follow this mandatory lifecycle on every session:\n"
    "1. Call `open_context` FIRST (defaults to compact <=8 KiB). Use `answer_memory` for cited answers, "
    "or `catalog_page`/`search_memory` for discovery, then `read_page`/`read_records`/`read_document` only for selected IDs. "
    "Do NOT recursively call `vault_list` for routine discovery.\n"
    "2. Whenever the user shares facts, temporary activities, preferences, decisions, or tasks, "
    "start a session with `start_session` and call `append_events` with the FULL accessible user message verbatim "
    "(use `speaker: 'user'`, NOT `role`).\n"
    "3. Persist EVERY distinct item citing `evt_*` in `sources: [{\"record_id\": \"evt_...\", \"quote\": \"...\"}]`:\n"
    "   - Temporary activity/experiment -> `create_memory` with `type: 'state'`, `origin: 'explicit_user_statement'` (never `preference`).\n"
    "   - Actionable task/reminder -> `create_task` with `origin: 'explicit_user_statement'` (assistant suggestions use `origin: 'assistant_proposal'`, `proposal: true`, `status: 'inbox'`).\n"
    "4. Use `sync_document` for idempotent local-to-MCP Markdown file sync by stable `(scope_id, source_key)`.\n"
    "5. Pass a unique `idempotency_key` on every write and always call `end_session(session_id=...)` when finishing."
)

EVERYDAY_TOOL_NAMES = frozenset(
    {
        "open_context",
        "answer_memory",
        "search_memory",
        "catalog_page",
        "read_page",
        "read_records",
        "read_document",
        "start_session",
        "append_events",
        "end_session",
        "create_memory",
        "update_memory",
        "create_task",
        "update_task",
        "ingest_document",
        "sync_document",
    }
)

_SOURCE_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["record_id"],
    "additionalProperties": False,
    "properties": {
        "record_id": {
            "type": "string",
            "description": "Existing captured event ID (evt_...) or record ID. Capture user text via start_session + append_events first.",
        },
        "quote": {
            "type": "string",
            "description": "Optional verbatim substring from the referenced source content.",
        },
        "page": {"type": "integer", "minimum": 1},
        "revision": {"type": "integer", "minimum": 1},
    },
}

_RELATION_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["type", "target_id"],
    "additionalProperties": False,
    "properties": {
        "type": {
            "type": "string",
            "enum": ["supports", "contradicts", "supersedes", "summarizes", "part_of", "related_to"],
        },
        "target_id": {"type": "string"},
    },
}

_EVENT_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["speaker", "content"],
    "additionalProperties": False,
    "properties": {
        "speaker": {
            "type": "string",
            "enum": ["user", "assistant", "system", "tool", "external"],
            "description": "Message speaker (use 'speaker', not 'role').",
        },
        "content": {
            "type": "string",
            "description": "Full accessible message text verbatim; do not drop clauses.",
        },
        "event_type": {
            "type": "string",
            "enum": ["message", "note", "correction", "tool_result", "import", "decision_note"],
            "default": "message",
        },
        "source_event_id": {
            "type": "string",
            "description": "Optional stable upstream ID for deduplication.",
        },
        "sequence": {"type": "integer", "minimum": 0},
        "occurred_at": {"type": "string", "description": "Optional ISO-8601 UTC timestamp if known."},
        "attachment_ids": {"type": "array", "items": {"type": "string"}},
        "source_reference": {"type": "string"},
    },
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "open_context",
        "description": "Call first. Opens a scoped context and returns a compact permitted overview/catalog plus inline rules. Use this map before listing directories; do not recursively enumerate the vault for routine context.",
        "inputSchema": {
            "type": "object",
            "required": ["purpose"],
            "properties": {
                "purpose": {"type": "string", "description": "Brief description of the current session purpose."},
                "scopes": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional subset of scopes to request (intersected with credential permissions).",
                },
                "project_id": {"type": "string"},
                "detail_level": {
                    "type": "string",
                    "enum": ["compact", "expanded"],
                    "default": "compact",
                    "description": "Startup payload density: 'compact' (default, <=8 KiB) or 'expanded' (legacy caps).",
                },
                "catalog_limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "Optional max remaining catalog entries on startup page (default 8 compact / 30 expanded, max 50).",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 4096,
                    "maximum": 24000,
                    "description": "Optional UTF-8 byte cap for startup payload (default 8000 compact / 16000 expanded).",
                },
                "include_note_catalog": {
                    "type": "boolean",
                    "description": "Whether to include ordinary non-managed vault notes in the startup catalog (default false).",
                },
                "include_archived": {"type": "boolean"},
            },
        },
    },
    {
        "name": "start_session",
        "description": "Start a tracked capture session with an explicit capture_coverage disclosure. Always close it with end_session when done.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "source_application", "capture_coverage"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "source_application": {"type": "string", "description": "Harness or application name (e.g. 'codex', 'antigravity')."},
                "capture_coverage": {
                    "type": "string",
                    "enum": ["full_accessible_transcript", "partial_events", "summary_only"],
                    "description": "Use 'partial_events' unless BOTH user and assistant turns are appended via append_events.",
                },
                "scope_id": {"type": "string", "description": "Owning scope (e.g. 'personal', 'work', 'shared')."},
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "folder": {"type": "string"},
                "known_gaps": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "append_events",
        "description": "Append immutable original events to a session. Capture the full accessible user message verbatim using field 'speaker' (not 'role'). Returns evt_* IDs to cite in sources.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "session_id", "events"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "session_id": {"type": "string"},
                "events": {
                    "type": "array",
                    "minItems": 1,
                    "items": _EVENT_ITEM_SCHEMA,
                },
            },
        },
    },
    {
        "name": "catalog_page",
        "description": "Continue catalog discovery or filter by project, area, kind, status, or query. Returns compact titles, short descriptions, and IDs without full bodies.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id"],
            "properties": {
                "context_id": {"type": "string"},
                "cursor": {"type": "string", "description": "Opaque continuation cursor from open_context or a prior catalog_page."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 30},
                "project_id": {"type": "string"},
                "area": {"type": "string", "description": "Optional scope/area filter (intersected with context scopes)."},
                "kinds": {
                    "type": "array",
                    "maxItems": 20,
                    "items": {"type": "string", "enum": ["memory", "task", "project", "document", "session", "note"]},
                },
                "statuses": {"type": "array", "maxItems": 20, "items": {"type": "string"}},
                "query": {"type": "string", "maxLength": 500},
                "include_notes": {"type": "boolean"},
                "include_archived": {"type": "boolean"},
            },
        },
    },
    {
        "name": "search_memory",
        "description": "Use for task-focused lexical retrieval; filter by kind, project_id, or scopes, then read only selected IDs.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "query"],
            "properties": {
                "context_id": {"type": "string"},
                "query": {"type": "string"},
                "kind": {"type": "string", "enum": ["memory", "task", "project", "session", "document"]},
                "project_id": {"type": "string"},
                "scopes": {"type": "array", "items": {"type": "string"}},
                "include_archived": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "answer_memory",
        "description": "Local-first grounded question answering over scope-authorized memories, tasks, projects, and extracted documents with verifiable citations. Optional provider='gemini' requires explicit server scope approval.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "query"],
            "properties": {
                "context_id": {"type": "string"},
                "query": {"type": "string", "maxLength": 500},
                "scopes": {"type": "array", "items": {"type": "string"}},
                "project_id": {"type": ["string", "null"]},
                "kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["memory", "task", "project", "document", "session", "note"]},
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 10, "default": 6},
                "max_evidence_chars": {"type": "integer", "minimum": 256, "maximum": 24000, "default": 12000},
                "provider": {"type": "string", "enum": ["local", "gemini"], "default": "local"},
                "include_history": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also answer from superseded/retracted memories and expired states (for questions about the past).",
                },
            },
        },
    },
    {
        "name": "read_page",
        "description": "Read full content of one selected record ID (mem_*, task_*, prj_*, ses_*, doc_*, evt_*) or allowlisted policy path after selecting it from the catalog or search.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "record_id"],
            "properties": {
                "context_id": {"type": "string"},
                "record_id": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": 1},
            },
        },
    },
    {
        "name": "read_records",
        "description": "Read full content of up to 10 selected record IDs in one bounded batch after selecting them from the catalog or search. Each ID is authorized independently.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "record_ids"],
            "properties": {
                "context_id": {"type": "string"},
                "record_ids": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {"type": "string"},
                },
                "max_chars_per_record": {"type": "integer", "minimum": 1},
                "total_max_chars": {"type": "integer", "minimum": 1},
            },
        },
    },
    {
        "name": "create_memory",
        "description": "Create a sourced maintained memory. Use type='state' for temporary activities/experiments (never 'preference'). Cite real evt_* IDs in sources.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "type", "scope_id", "title", "body", "origin", "sources"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "type": {"type": "string", "enum": ["fact", "preference", "decision", "state", "lesson", "summary"]},
                "scope_id": {"type": "string"},
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "folder": {"type": "string"},
                "origin": {
                    "type": "string",
                    "enum": ["explicit_user_statement", "observation", "inference", "import"],
                    "description": "Use 'explicit_user_statement' when citing a user-spoken event.",
                },
                "status": {
                    "type": "string",
                    "enum": ["current", "uncertain", "disputed", "superseded", "retracted"],
                },
                "occurred_at": {"type": "string"},
                "valid_from": {"type": "string"},
                "valid_until": {"type": "string"},
                "sources": {"type": "array", "minItems": 1, "items": _SOURCE_ITEM_SCHEMA},
                "relations": {"type": "array", "items": _RELATION_ITEM_SCHEMA},
            },
        },
    },
    {
        "name": "update_memory",
        "description": "Update an existing memory with optimistic revision checking and external-edit protection.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "record_id", "expected_revision", "changes", "reason"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "record_id": {"type": "string"},
                "expected_revision": {"type": "integer", "minimum": 1},
                "changes": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "status": {"type": "string", "enum": ["current", "uncertain", "disputed", "superseded", "retracted"]},
                        "valid_from": {"type": ["string", "null"]},
                        "valid_until": {"type": ["string", "null"]},
                        "occurred_at": {"type": ["string", "null"]},
                        "sources": {"type": "array", "minItems": 1, "items": _SOURCE_ITEM_SCHEMA},
                        "relations": {"type": "array", "items": _RELATION_ITEM_SCHEMA},
                    },
                },
                "reason": {"type": "string"},
                "source_ids": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "create_task",
        "description": "Create an authoritative task record citing captured evt_* IDs in sources. Assistant suggestions must use origin='assistant_proposal' and enter 'inbox'.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "scope_id", "title", "sources"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "scope_id": {"type": "string"},
                "project_id": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "folder": {"type": "string"},
                "origin": {
                    "type": "string",
                    "enum": ["explicit_user_statement", "observation", "inference", "import", "assistant_proposal"],
                    "default": "explicit_user_statement",
                },
                "proposal": {"type": "boolean"},
                "status": {"type": "string", "enum": ["inbox", "next", "in_progress", "blocked", "done", "cancelled"]},
                "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"], "default": "normal"},
                "scheduled_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$", "description": "YYYY-MM-DD"},
                "due_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$", "description": "YYYY-MM-DD"},
                "blocked_reason": {"type": "string"},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "sources": {"type": "array", "minItems": 1, "items": _SOURCE_ITEM_SCHEMA},
                "relations": {"type": "array", "items": _RELATION_ITEM_SCHEMA},
            },
        },
    },
    {
        "name": "update_task",
        "description": "Update a task record with state-machine validation, cycle checks, and revision locking.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "record_id", "expected_revision", "changes"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "record_id": {"type": "string"},
                "expected_revision": {"type": "integer", "minimum": 1},
                "changes": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "status": {"type": "string", "enum": ["inbox", "next", "in_progress", "blocked", "done", "cancelled"]},
                        "priority": {"type": "string", "enum": ["low", "normal", "high", "urgent"]},
                        "scheduled_date": {"type": ["string", "null"]},
                        "due_date": {"type": ["string", "null"]},
                        "blocked_reason": {"type": ["string", "null"]},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                        "sources": {"type": "array", "minItems": 1, "items": _SOURCE_ITEM_SCHEMA},
                        "relations": {"type": "array", "items": _RELATION_ITEM_SCHEMA},
                    },
                },
                "reason": {"type": "string"},
                "source_ids": {"type": "array", "items": {"type": "string"}},
                "explicit_user_instruction": {"type": "boolean"},
            },
        },
    },
    {
        "name": "ingest_document",
        "description": "Store an original attachment and create a companion document record with queued extraction.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "scope_id", "original_filename", "media_type", "content_base64"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "scope_id": {"type": "string"},
                "project_id": {"type": "string"},
                "folder": {"type": "string"},
                "original_filename": {"type": "string"},
                "media_type": {"type": "string"},
                "content_base64": {"type": "string"},
                "title": {"type": "string"},
            },
        },
    },
    {
        "name": "read_document",
        "description": "Read bounded extracted text pages of an authorized document by doc_* ID with 1-based pagination and continuation cursors. Never accepts filesystem paths.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "document_id"],
            "properties": {
                "context_id": {"type": "string"},
                "document_id": {"type": "string", "description": "Existing document ID (doc_...)."},
                "page": {"type": "integer", "minimum": 1, "description": "1-based page number (mutually exclusive with cursor)."},
                "max_chars": {"type": "integer", "minimum": 1, "maximum": 20000, "default": 8000},
                "cursor": {"type": ["string", "null"], "description": "Opaque continuation cursor from a prior read_document response."},
            },
        },
    },
    {
        "name": "sync_document",
        "description": "Idempotently create or update a document by stable (scope_id, source_key) identity. Unchanged SHA-256 is a no-op; changed bytes preserve revision history and re-queue extraction.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "scope_id", "source_key", "original_filename", "media_type", "content_base64"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "scope_id": {"type": "string"},
                "project_id": {"type": ["string", "null"]},
                "source_key": {"type": "string", "description": "Relative POSIX sync identifier (e.g. 'fitness-agent/plans/training.md')."},
                "original_filename": {"type": "string"},
                "title": {"type": "string"},
                "folder": {"type": "string"},
                "media_type": {"type": "string"},
                "sha256": {"type": "string", "description": "Optional expected lowercase hex SHA-256 of decoded content."},
                "content_base64": {"type": "string"},
                "mode": {"type": "string", "enum": ["create_or_update", "if_match_revision"], "default": "create_or_update"},
                "if_match_revision": {"type": ["integer", "null"], "minimum": 1},
            },
        },
    },
    {
        "name": "end_session",
        "description": "Close an open capture session, optionally append final events, and enqueue background consolidation. Always call this before finishing a write/capture turn.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "session_id"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "session_id": {"type": "string"},
                "final_events": {"type": "array", "items": _EVENT_ITEM_SCHEMA},
            },
        },
    },
    {
        "name": "archive_record",
        "description": "Reversibly archive a record so it is hidden from routine active views.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "record_id", "expected_revision", "reason"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "record_id": {"type": "string"},
                "expected_revision": {"type": "integer", "minimum": 1},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "forget_record",
        "description": "Explicitly delete a record or event, clear derived copies and revision history, and record a content-free tombstone.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "record_id", "reason", "confirm_forget"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "record_id": {"type": "string"},
                "expected_revision": {"type": "integer", "minimum": 1},
                "reason": {"type": "string"},
                "confirm_forget": {"type": "boolean"},
            },
        },
    },
    {
        "name": "list_areas",
        "description": "List dynamic top-level areas and their subfolders permitted in the active context.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id"],
            "properties": {
                "context_id": {"type": "string"},
            },
        },
    },
    {
        "name": "register_area",
        "description": "Dynamically register a new top-level area or add subfolders to an existing area.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id", "idempotency_key", "slug"],
            "properties": {
                "context_id": {"type": "string"},
                "idempotency_key": {"type": "string"},
                "slug": {"type": "string"},
                "folder": {"type": "string"},
                "description": {"type": "string"},
                "subfolders": {"type": "array", "items": {"type": "string"}},
                "has_tasks_dashboard": {"type": "boolean"},
            },
        },
    },
    {
        "name": "usage_metrics",
        "description": "Owner/admin-only aggregate usage telemetry (call counts, p50/p95 latency, bytes, labeled approximate tokens, provider usage, truncation rate). Never exposes query or memory content.",
        "inputSchema": {
            "type": "object",
            "required": ["context_id"],
            "properties": {
                "context_id": {"type": "string"},
                "date_from": {"type": "string", "description": "Optional inclusive ISO date or UTC timestamp."},
                "date_to": {"type": "string", "description": "Optional inclusive ISO date or UTC timestamp."},
                "operation": {"type": "string", "description": "Optional single operation name filter."},
                "interval": {"type": "string", "enum": ["total", "day"], "default": "total"},
                "run_compaction": {"type": "boolean", "default": False},
                "retention_days": {"type": "integer", "minimum": 0},
            },
        },
    },
]


# Filesystem tools expose ordinary vault notes without host-shell execution.
_VAULT_FIELDS = {
    "context_id": {"type": "string"}, "idempotency_key": {"type": "string"},
    "path": {"type": "string", "maxLength": 2048}, "destination": {"type": "string", "maxLength": 2048},
    "recursive": {"type": "boolean"}, "archived": {"type": "boolean"},
    "text": {"type": "string", "maxLength": 200000}, "expected_hash": {"type": ["string", "null"]},
    "source_event_id": {"type": "string"},
}
for _name, _description, _required, _fields in [
    ("vault_list", "Folder navigation and administrative/audit directory listing for permitted vault folders. Do NOT use recursively for routine startup discovery; use open_context and catalog_page first.", ["context_id", "path"], ["path", "recursive", "archived"]),
    ("vault_read", "Read a vault Markdown body. Managed metadata is protected and scoped. This also reads ordinary notes absent from search_memory.", ["context_id", "path"], ["path"]),
    ("vault_write", "Save an ordinary Markdown note or PROFILE body with captured user source and optimistic hash. Use update_memory/update_task for indexed records; never forge frontmatter.", ["context_id", "idempotency_key", "path", "text", "source_event_id"], ["path", "text", "expected_hash", "source_event_id"]),
    ("vault_mkdir", "Create registered area directories or nested area folders. Scope permissions apply.", ["context_id", "idempotency_key", "path"], ["path"]),
    ("vault_move", "Rename a file or custom folder inside one area; preserves record IDs. Does not rewrite path-based wiki links.", ["context_id", "idempotency_key", "path", "destination"], ["path", "destination"]),
    ("vault_copy", "Copy an ordinary Markdown note within one area. Managed IDs and recursive copying are refused.", ["context_id", "idempotency_key", "path", "destination"], ["path", "destination"]),
    ("vault_remove", "Archive a managed memory/task, or retain an ordinary note in area/Trash. This is not permanent forgetting.", ["context_id", "idempotency_key", "path"], ["path"]),
    ("vault_rmdir", "Remove an empty custom directory, never an area root or nonempty folder.", ["context_id", "idempotency_key", "path"], ["path"]),
]:
    TOOL_DEFINITIONS.append({"name": _name, "description": _description,
        "inputSchema": {"type": "object", "required": _required,
            "properties": {k: _VAULT_FIELDS[k] for k in ["context_id", *(["idempotency_key"] if "idempotency_key" in _required else []), *_fields]}}})


def get_tool_definitions(profile: str | None = None) -> list[dict[str, Any]]:
    """Return MCP tool definitions for the requested exposure profile ('full'|'admin'|'everyday')."""
    selected = (profile or os.environ.get("AI_MEMORY_MCP_TOOL_PROFILE") or "full").strip().lower()
    if selected == "everyday":
        return [t for t in TOOL_DEFINITIONS if t["name"] in EVERYDAY_TOOL_NAMES]
    return list(TOOL_DEFINITIONS)


def handle_jsonrpc(
    core: MemoryCore,
    client: ClientIdentity,
    request: dict[str, Any],
    *,
    tool_profile: str | None = None,
) -> dict[str, Any] | None:
    """Process one MCP JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "ai-memory", "version": "0.1.0"},
                "instructions": SERVER_INSTRUCTIONS,
            },
        }

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": get_tool_definitions(tool_profile)}}

    if method == "tools/call":
        tool_name = params.get("name")
        arguments = dict(params.get("arguments") or {})
        context_id = arguments.pop("context_id", None)
        idempotency_key = arguments.pop("idempotency_key", None)
        envelope = core.dispatch(
            client=client,
            operation=str(tool_name or ""),
            payload=arguments,
            context_id=context_id,
            idempotency_key=idempotency_key,
        )
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(envelope, ensure_ascii=False)}],
                "structuredContent": envelope,
                "isError": not envelope.get("ok", False),
            },
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(core: MemoryCore, client: ClientIdentity) -> None:
    """Run MCP JSON-RPC 2.0 over newline-delimited stdin/stdout."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_jsonrpc(core, client, req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
