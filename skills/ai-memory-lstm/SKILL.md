---
name: ai-memory-lstm
description: >-
  Maintain a user-selected local LSTM-style Markdown memory folder (cell_state,
  hidden_state, plans, monthly logs, forget_gate) during ongoing conversations and
  idempotently sync only changed files into AI Memory via MCP `sync_document`.
  Load when the user asks to track long-running personal/project context, maintain
  LSTM-style local notes, or sync local memory files with AI Memory.
---

# AI Memory LSTM Skill (Local Capture & Idempotent MCP Sync)

Maintain a human-readable, local LSTM-style Markdown memory folder and synchronize changed files into a scoped **AI Memory** MCP server without duplicating records, overwriting user text, or leaking secrets.

## Settings Contract

Every tracked domain requires explicit user configuration before writing or syncing:

```yaml
memory_root: "<user-selected path>"   # Required before writing locally; NEVER scan ~ or ~/Documents
domain: "fitness"                     # Folder name under memory_root
scope_id: "personal"                  # Target AI Memory scope (must match credential permissions)
sync_mode: "manual"                   # manual (default) | auto_on_checkpoint
checkpoint: "end_of_session"          # end_of_session | explicit_sync_only
include_archived: false
```

- **Local persistence and remote sync are separate toggles.** `sync_mode: manual` is the safe default.
- Never assume `~/Documents` or the home directory is eligible for scanning or upload. If `memory_root` is unset and the user asks to persist memory, ask them to choose a folder first; otherwise keep the conversation ephemeral.
- Never store bearer tokens, API keys, passwords, or private SSH keys in any Markdown file or in `.ai-memory-sync.json`.

## Per-Turn Decision Procedure

On every turn where this skill is active:

1. **Classify the message:** Identify durable facts/constraints, goals/preferences, accepted decisions, temporary state/symptoms/experiments, tasks, dated progress/log events, or no memory-worthy content.
2. **Separate user truth from agent suggestions:**
   - Explicit user statements may be recorded as sourced user facts/decisions/tasks.
   - Assistant suggestions and unconfirmed plans **must** remain under a `Draft proposal` section until explicitly accepted by the user.
   - Mark uncertain or inferred statements explicitly as inferred/uncertain.
3. **Log first (append-only):** Append the original dated event to `logs/YYYY-MM.md` with date/time and source reference (e.g., `evt_*` if captured via MCP, or session/turn timestamp).
4. **Distill selectively into the right LSTM file** (see [references/capture-and-update.md](./references/capture-and-update.md)):
   - `state/cell_state.md` — **stable, sourced facts, goals, durable constraints, milestones** only.
   - `state/hidden_state.md` — **current phase, latest status, temporary activities/symptoms, near-term priorities, active risks**.
   - `plans/<topic>.md` — **accepted plans**; keep unaccepted suggestions in a clearly labeled `Draft proposal` section.
   - `archive/forget_gate.md` — **compact lessons learned and superseded phase notes**; never silently erase source logs.
   - Preserve user-authored prose and edit only the relevant section.
5. **Handle corrections transparently:** When the user corrects a prior fact or plan, update the active summary, preserve the original log entry, and record the correction/supersession note (never silently rewrite history).
6. **Retrieve efficiently from AI Memory:**
   - Call `open_context` (default `compact`) once at session start.
   - Prefer `answer_memory(query)` for concise cited answers, `search_memory` / `catalog_page` for discovery, and `read_page` / `read_document` only for selected relevant IDs.
7. **Sync only changed files at checkpoint:**
   - Only sync when the user explicitly requests a sync, or when `sync_mode: auto_on_checkpoint` is opted in for this exact `(memory_root, domain, scope_id)`.
   - Hash candidate Markdown files, compare against `.ai-memory-sync.json`, and send **only changed files** via `sync_document` with `idempotency_key: "sync:<source_key>:<sha256>"`.
   - Emit a per-file report showing `created` / `updated` / `unchanged` / `conflict` / `error`, remote `document_id`, and `revision`.

## Failure, Conflict & Deletion Guardrails

- **MCP unreachable:** Keep local Markdown edits intact, report unsynced files, and retry later with the exact same `idempotency_key`.
- **Extraction pending/failed:** Do not re-upload an unchanged file while `extraction_status` is `pending`; surface extraction status clearly.
- **Revision conflict:** Use `if_match_revision` when updating a previously synced file; if the server has a newer revision, stop and report conflict metadata rather than overwriting silently.
- **Local deletion / rename:** Never auto-delete or auto-forget remote documents when a local file is removed or renamed. Report it and require an explicit user-authorized `archive_record` or `forget_record`.
- **Scope mismatch:** Fail closed. Never automatically retry under `shared` or `owner`.

## References & Templates

- File layout & roles: [references/file-layout.md](./references/file-layout.md)
- Capture, distillation & correction rules: [references/capture-and-update.md](./references/capture-and-update.md)
- Sync protocol, manifest & recovery: [references/sync-and-recovery.md](./references/sync-and-recovery.md)
- Client installation & MCP setup: [references/client-setup.md](./references/client-setup.md)
- Starter templates: [templates/cell_state.md](./templates/cell_state.md), [templates/hidden_state.md](./templates/hidden_state.md), [templates/monthly_log.md](./templates/monthly_log.md), [templates/plan.md](./templates/plan.md), [templates/forget_gate.md](./templates/forget_gate.md)
- Deterministic manifest & payload helper: [scripts/sync_manifest.py](./scripts/sync_manifest.py)
