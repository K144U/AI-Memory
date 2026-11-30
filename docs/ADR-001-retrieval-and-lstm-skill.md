# ADR-001: Compact Retrieval, Scoped Query Answering, Telemetry, and Portable LSTM Skill

**Date:** 2026-12-01  
**Status:** Accepted

## Context

Agents connecting to `ai-memory` previously received an expanded startup bootstrap packet (up to 16 KiB with recent memories, profile excerpt, and up to 30 catalog entries), lacked a bounded MCP read path for extracted document pages, lacked a single-step cited query-answering operation, lacked privacy-safe per-call operational telemetry, and lacked an idempotent upsert contract for syncing local LSTM-style Markdown memory folders.

## Decisions

1. **Compact `open_context` by default (`WP1`):**
   - `open_context` accepts `detail_level` in `{"compact", "expanded"}`, defaulting to `"compact"` with `bootstrap_version: 2`.
   - Compact mode caps default catalog page size at `8` entries and `8,000` UTF-8 bytes, omits `profile_excerpt`, empties `recent_memories` (while preserving the key), caps `daily_tasks` at 3 per bucket and `active_projects` at 3, and adds `current_focus` (up to 3 current state/decision records capped at 160-char descriptions).
   - `detail_level="expanded"` preserves the legacy caps (`30` entries / `16,000` bytes, up to `15` recent memories, scope-checked `profile_excerpt`) as a clean rollback path.

2. **Bounded Document Reads (`WP2`):**
   - Expose `read_document` as a read-only MCP operation reading strictly from the bounded extraction cache (`runtime/extractions/<doc_id>.json`) after per-ID scope authorization, with one-based pagination and context/revision-bound cursors. Never accept client-supplied filesystem paths.

3. **Local-First `answer_memory` with Strictly Gated Optional Gemini (`WP3`):**
   - `answer_memory` defaults to `provider="local"` (zero network calls, deterministic cited extractive response with categorical `evidence_status` in `{"sufficient", "partial", "none"}`).
   - Optional `provider="gemini"` is strictly opt-in per call and gated by `AI_MEMORY_GEMINI_ANSWER_SCOPES`, which **defaults empty** and is configured completely separately from `AI_MEMORY_EXTERNAL_SCOPES` (consolidation). Wildcards are forbidden.
   - Local code selects and bounds evidence first; every evidence chunk's `scope_id` must be approved before calling Gemini, and every returned citation/quote is strictly verified against supplied chunks with automatic fallback to the local extractive answer on error or validation failure.

4. **Privacy-Safe Operational Telemetry (`WP4`):**
   - All dispatched calls record a metadata-only `OperationMetric` row in SQLite (`operation_metrics`) with zero user content (no queries, answers, titles, snippets, quotes, or secrets).
   - `usage_metrics` is owner/admin-only (requires wildcard `"*"` scope) and returns aggregates only (counts, p50/p95 latency, bytes, labeled approximate response tokens, exact provider usage tokens, truncation/error rates).

5. **Mnemo Portable Memory Skill & Idempotent `sync_document` (`WP5`):**
   - The portable skill (`skills/mnemo/`) stores each domain under `~/Documents/<domain>/` by default (strictly scoped to that domain folder — never scanning unrelated files in `~` or `~/Documents`) and defaults to `sync_mode: "manual"` until the user explicitly opts a domain/scope into `auto_on_checkpoint`.
   - `sync_document` provides stable `(scope_id, source_key)` upsert semantics with server-side SHA-256 verification, unchanged no-op detection, revision preservation + cache invalidation on updates, and optional `if_match_revision` optimistic conflict checking.
   - Raw user events remain immutable; LSTM files and remote document records are derived artifacts.

6. **External Processor Boundary:**
   - The Gemini API adapter is treated as an external data processor. Operators must explicitly configure the model, non-wildcard answer scopes, and an owner-only secret file outside `AI_MEMORY_HOME` and the Git repository before enabling Gemini answering.
