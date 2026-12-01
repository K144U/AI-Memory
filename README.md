# Mnemo (`ai-memory`)

**Mnemo** is a self-hosted, user-owned, Obsidian-readable persistent memory service (`ai-memory` package & MCP server) that lets AI coding agents and harnesses (Antigravity, Codex, Claude Desktop, Cursor, etc.) share durable project and personal context across machines over **MCP (Model Context Protocol)** and localhost HTTP.

> **Related Docs:** For step-by-step installation and remote host setup, see [DEPLOYMENT-GUIDE.md](./DEPLOYMENT-GUIDE.md). For architecture decisions, see [docs/ADR-001-retrieval-and-lstm-skill.md](./docs/ADR-001-retrieval-and-lstm-skill.md) and [AI-Memory-System-Design.md](./AI-Memory-System-Design.md).

---

## Core Architectural Principles

- **Files-First Durability:** Canonical state lives in plain Obsidian-compatible Markdown files with YAML frontmatter (`vault/`) and immutable JSON event logs (`records/`), never locked inside an opaque database.
- **Rebuildable Search & Catalog Index:** A local SQLite WAL + FTS5 database (`runtime/memory.sqlite3`) powers fast two-stage retrieval and can be completely rebuilt from Markdown at any time (`ai-memory rebuild-index`).
- **Scope-First Isolation:** Every client credential is bound to explicit hierarchical scopes (e.g., `["*"]`, `["shared", "work"]`, `["shared", "personal"]`). Scope permissions are enforced in SQL before counting, ranking, excerpting, or browsing.
- **Sourced Writes & Epistemic Discipline:** Maintained memories and tasks must cite captured immutable events (`evt_*`). Temporary activities are stored as time-bounded `state` records rather than lasting preferences, and assistant suggestions are quarantined as `inbox` proposals.
- **Crash-Safe, Obsidian-Friendly Mutations:** Writes pass through a serialized, `flock`-guarded mutation journal with atomic `fsync` + `os.replace` writes and pre-prepare/pre-apply content-hash checks so manual Obsidian edits are never silently overwritten.
- **Zero External AI Required by Default:** Consolidation, short-description extraction, and catalog ranking run 100% locally and deterministically; optional Gemini consolidation is strictly opt-in per explicit scope.

---

## System Architecture

### High-Level Component Diagram

```mermaid
flowchart TB
    subgraph Clients["AI Agents & Human Clients"]
        AGENTS["AI Harnesses<br/>(Antigravity, Codex, Cursor, Claude)"]
        CLI_USER["Admin CLI<br/>(ai-memory)"]
        BROWSER["Browser Vault TUI<br/>(localhost SSH tunnel)"]
    end

    subgraph Transport["Transport & Auth Boundary"]
        BRIDGE["SSH Stdio Bridge<br/>scripts/mcp_client.py<br/>(BatchMode=yes, host-side tokens)"]
        HTTP["Loopback HTTP Server<br/>http_server.py (127.0.0.1:8765)<br/>/mcp, /v1/ops, /health, /tui"]
        AUTH["Access & Browser Auth<br/>access.py (SHA-256 Bearer tokens)<br/>ui_auth.py (1-use tickets + HttpOnly cookie)"]
    end

    subgraph Core["Unified Application Core (core.py · MemoryCore)"]
        MCP["MCP JSON-RPC 2.0 Adapter<br/>mcp_server.py (29 tools, profiles)"]
        CATALOG["Compact Retrieval & Answering<br/>catalog.py + catalog_service.py<br/>views.py + answering.py"]
        DOMAIN["Domain Engines<br/>tasks.py (state machine & DAG)<br/>scopes.py (AreaRegistry)<br/>vault_terminal.py (scoped FS)"]
        SCHEMAS["Schema Validation & Telemetry<br/>schemas.py (6 JSON Schemas)<br/>operation_metrics (privacy-safe)"]
    end

    subgraph Durability["Crash-Safe Durability & Projection"]
        JOURNAL["MutationJournal + Write Lock<br/>journal.py (fcntl.flock + state machine)"]
        STORAGE["Atomic Filesystem Storage<br/>storage.py (tmp -> fsync -> os.replace)"]
        SQLITE[("SQLite WAL + FTS5 Index<br/>runtime/memory.sqlite3<br/>(records, vault_notes, relations,<br/>events, cursors, jobs, tombstones)")]
    end

    subgraph DataRoot["Canonical Data Root (AI_MEMORY_HOME)"]
        VAULT["vault/<br/>Obsidian Markdown + Frontmatter<br/>(Shared/, Work/, Personal/, System/,<br/>TODAY.md, SUMMARY.md)"]
        RECORDS["records/<br/>Immutable events, revision snapshots,<br/>binary attachments"]
        JFILES["journal/ & config/<br/>mut_*.json, credentials.json, areas.json"]
    end

    subgraph Async["Background Worker (worker.py)"]
        WORKER["Single Bounded Worker Thread<br/>(2s poll, 15s vault reconcile, leased jobs)"]
        DOCS["Document Extraction<br/>documents.py (pdftotext + Tesseract OCR)"]
        CONSOL["Consolidation Pipeline<br/>consolidation.py + provider_config.py<br/>(Deterministic Stub / Opt-in Scoped Gemini)"]
    end

    AGENTS --> BRIDGE --> HTTP
    BROWSER --> HTTP
    CLI_USER --> Core
    HTTP --> AUTH
    AUTH --> MCP --> Core
    HTTP --> Core

    Core --> CATALOG
    Core --> DOMAIN
    Core --> SCHEMAS
    CATALOG --> SQLITE

    Core --> JOURNAL --> STORAGE
    STORAGE --> VAULT
    STORAGE --> RECORDS
    JOURNAL --> JFILES
    Core --> SQLITE

    WORKER --> SQLITE
    WORKER --> DOCS --> JOURNAL
    WORKER --> CONSOL --> Core
    WORKER -. "reconcile manual edits" .-> VAULT
```

---

## Implemented Subsystems

### 1. Canonical Storage & Data Model (`storage.py`, `schemas.py`, `scopes.py`, `frontmatter.py`)

All durable data lives outside the repository under `AI_MEMORY_HOME` (default `./memory-home`):

```text
<AI_MEMORY_HOME>/
├── vault/                        # Obsidian-readable Markdown vault
│   ├── PROFILE.md                # User profile (defaults to 'personal' scope)
│   ├── START-HERE.md             # Protected entry guide
│   ├── TODAY.md                  # Derived daily task dashboard
│   ├── SUMMARY.md                # Derived owner overview (never served raw to restricted clients)
│   ├── System/                   # Protected policy rules (READ, CREATE, UPDATE, DELETE, MEMORY, TASKS) & templates
│   ├── Shared/                   # Cross-cutting preferences & knowledge
│   ├── Work/                     # Work projects, tasks, sessions, memories, documents + TASKS.md
│   └── Personal/                 # Personal projects, tasks, sessions, memories, documents + TASKS.md
├── records/
│   ├── events/                   # Immutable verbatim event records (evt_*)
│   ├── revisions/<record_id>/    # Retrievable prior revision snapshots (rev_0001.json, ...)
│   └── attachments/              # Untouched original binary uploads (up to 25 MiB)
├── journal/                      # Durable multi-file mutation journals (mut_*.json)
├── config/
│   ├── credentials.json          # Owner-only (0600) SHA-256 hashed client tokens (never inside vault/)
│   └── areas.json                # Dynamic top-level area registry
├── schemas/                      # Copied JSON Schemas for validation
└── runtime/
    ├── memory.sqlite3            # Rebuildable SQLite WAL + FTS5 index
    ├── write.lock                # Cross-process advisory lock file
    └── extractions/              # Cached document extraction JSON outputs
```

- **Schema-Validated Record Types (`schemas/`):** `event`, `session`, `memory` (`fact`, `preference`, `decision`, `state`, `lesson`, `summary`), `task`, `project`, and `document`.
- **Dynamic Areas & Nested Scopes (`scopes.py`):** Default areas (`shared`, `work`, `personal`) can be extended at runtime via `register_area` or `ai-memory add-area`, supporting up to 6 levels of hierarchical scope nesting (e.g., `personal/hobbies/robotics`) with reserved-name and case-insensitive folder-collision guards.

---

### 2. Compact Startup, Grounded Query Answering & Bounded Document Reads (`catalog.py`, `catalog_service.py`, `views.py`, `answering.py`)

To keep agent context windows lean, retrieval is compact by default and demand-driven:

```mermaid
sequenceDiagram
    participant Agent
    participant Core as MemoryCore / Answering / Catalog
    participant DB as SQLite WAL + FTS5

    Agent->>Core: 1. open_context(purpose, detail_level="compact")
    Core->>DB: Scope-filtered SQL counts + current_focus + bounded metadata
    Core-->>Agent: context_id + bootstrap_version=2 (<=8 KiB)<br/>(current_focus, bounded tasks, compact catalog + next_cursor)

    Agent->>Core: 2. answer_memory(query, provider="local"|"gemini")
    Core->>DB: Scope-first FTS5 AND/OR search + bounded evidence fetch
    Core-->>Agent: Concise cited answer + evidence_status (sufficient|partial|none)

    opt Deeper inspection
        Agent->>Core: 3. catalog_page / read_page / read_records / read_document
        Core->>DB: Independent per-ID scope & revision-cursor checks
        Core-->>Agent: Bounded Markdown body or paginated extracted document slice
    end
```

- **Compact-by-Default Startup (`open_context`):** Defaults to `detail_level="compact"` (`bootstrap_version: 2`, `8` catalog entries, `8,000` UTF-8 bytes exact measured budget, up to 3 `current_focus` items capped at 160 chars, 3 tasks per bucket, 3 projects, no `profile_excerpt`, empty `recent_memories`). Pass `detail_level="expanded"` for legacy caps (`30` entries / `16,000` bytes).
- **Local-First Grounded Answering (`answer_memory`):** Searches authorized scopes via SQLite FTS5, fetches bounded evidence (up to `12,000` chars default / `24,000` max, reading extracted document pages via `read_document`), and synthesizes a deterministic cited extractive answer offline (`provider="local"`). Optional `provider="gemini"` requires explicit non-wildcard `AI_MEMORY_GEMINI_ANSWER_SCOPES` (defaults empty, separate from consolidation), verifies every chunk's scope before sending, strictly validates every returned citation ID/page/revision/verbatim quote, and automatically falls back to the local answer on transport or validation failure.
- **Bounded Document Reads (`read_document`):** Reads cached extracted pages by `doc_*` ID (never accepts filesystem paths) with 1-based pagination, `max_chars` clamping (`8,000` default / `20,000` max), UTF-8 byte bounds, and revision/context-bound continuation cursors (`dcur_*`). Pending/failed extractions return structured status errors without leaking raw attachment bytes.
- **Deterministic Ranking & Context-Bound Cursors:** Baseline browse uses an 8-bucket priority order; query search blends normalized BM25 (`0.50`), project match (`0.20`), kind/status (`0.15`), type-specific freshness decay (`0.10`), and permitted relations (`0.05`). Opaque `cur_*` and `dcur_*` tokens validate against `(version, context_id, client_id, scope_hash, filter_hash, expires_at)`.
- **Privacy-Safe Operational Telemetry (`operation_metrics`, `usage_metrics`):** Every dispatched call records a metadata-only metric row (latency, request/response bytes, labeled approximate UTF-8/4 response tokens, truncation, outcome, and exact provider `usageMetadata` counters when supplied) with zero user content. Owner-only `usage_metrics` returns aggregate stats and supports daily retention compaction.
- **Mnemo Portable Skill & Idempotent Sync (`skills/mnemo/`, `sync_document`):** Maintains structured local Markdown domain folders under `~/Documents/<domain>/` (`cell_state.md`, `hidden_state.md`, `plans/*.md`, append-only `logs/YYYY-MM.md`, `forget_gate.md`, `.ai-memory-sync.json`) with `sync_mode: manual` default and idempotent `(scope_id, source_key)` upserts via `sync_document` (unchanged hash is a no-op; updates preserve revision snapshots + historical attachment copies and invalidate extraction caches).

---

### 3. Crash-Safe Mutation Journal & External-Edit Protection (`journal.py`, `storage.py`)

Every mutating operation executes inside `MutationJournal.mutation_boundary()` (combining an in-process `threading.RLock` with a POSIX cross-process `fcntl.flock` on `runtime/write.lock`):

```mermaid
stateDiagram-v2
    [*] --> Received
    Received --> Validating: Path safety, policy protection & before-hash check
    Validating --> Prepared: Persist journal entry before touching targets
    Prepared --> Applying: Re-verify disk hashes right before write (R10)
    Applying --> Conflict: Intervening manual edit detected (preserved)
    Applying --> Committed: Atomic tmp -> fsync -> os.replace + dir fsync
    Committed --> Projecting: Update SQLite index & derived views
    Projecting --> Completed: Strip payload body & finalize journal
    Projecting --> ProjectionPending: Projection error (replayed on recovery)

    Prepared --> Recovering: Startup crash recovery
    Applying --> Recovering: Startup crash recovery
    Recovering --> Applying: Disk matches before/after hash (safe roll-forward)
    Recovering --> RepairRequired: Disk diverged (quarantined, edits preserved)
```

- **Optimistic Concurrency & External-Edit Safety:** Updates check both `expected_revision` and the exact on-disk SHA-256 content hash twice (during `Validating` and again right before `Applying`). Manual Obsidian edits trigger a `revision_conflict` instead of data loss, and reconciliation bumps revisions automatically.
- **Durable Idempotency:** Every mutating operation requires an `idempotency_key`; receipts are keyed by `(client_id, idempotency_key)` in SQLite and correlated with the mutation journal so retried requests replay safely.
- **Revision History & Explicit Forgetting:** Prior revisions are archived to `records/revisions/<record_id>/rev_NNNN.json` before overwrites. `forget_record` (gated by `can_forget` + `confirm_forget: true`) purges the canonical file, binary attachments, extraction caches, index rows, and revision history, leaving only a content-free tombstone in SQLite.

---

### 4. Security, Scopes & Scoped Vault Terminal (`access.py`, `ui_auth.py`, `vault_terminal.py`)

- **Credential & Scope Enforcement:** Client bearer tokens (`aim_*`) are stored only as SHA-256 hashes in `config/credentials.json` (`0600`) and verified via constant-time `hmac.compare_digest`. Effective session permissions are strictly `credential_scopes ∩ requested_scopes`. Out-of-scope records, projects, and paths return `not_found_or_unavailable` to prevent existence leaks.
- **Protected Policy Files:** `START-HERE.md` and `System/**` are immutable to ordinary memory and vault operations.
- **Scoped Vault Filesystem (`vault_terminal.py`):** Exposes safe Markdown navigation/editing (`vault_list`, `vault_read`, `vault_write`, `vault_mkdir`, `vault_move`, `vault_copy`, `vault_remove`, `vault_rmdir`) with strict symlink rejection, traversal checks, per-file scope verification, and no host-shell execution. `vault_remove` reversibly archives managed records or moves ordinary notes to `<Area>/Trash` (never permanent forgetting).
- **Localhost Web Vault TUI (`web/`, `ui_auth.py`):** Served at `/` and `/tui` with strict CSP headers. Authentication uses a single-use 60-second ticket issued over SSH (`scripts/issue_ui_ticket.py` → `POST /v1/ui/ticket`), exchanged at `POST /v1/ui/login` for a 12-hour `HttpOnly; SameSite=Strict` cookie (`ghostshell_ui`), and protected on every request by `Host`, `Origin`, and `X-Ghostshell-UI: 1` CSRF checks.

---

### 5. Task State Machine & Derived Views (`tasks.py`, `views.py`)

- **Task Lifecycle Validation:** Enforces explicit transitions across `inbox`, `next`, `in_progress`, `blocked`, `done`, and `cancelled`:
  - Moving to `blocked` requires a `blocked_reason` or an unresolved dependency.
  - Moving to `done` requires supporting `source_ids` or `explicit_user_instruction`.
  - Reopening from `done`/`cancelled` to `next` requires an explicit reason.
  - Direct and transitive dependency cycles are rejected via graph traversal.
- **Auto-Generated Markdown Dashboards:** `MemoryCore.refresh_derived_views()` regenerates `TODAY.md` (Overdue, Scheduled Today, In Progress, Blocked, Suggested Next & Inbox in local timezone), per-area `TASKS.md` boards, and the owner-only `SUMMARY.md`.

---

### 6. Background Worker, Document Extraction & Consolidation (`worker.py`, `documents.py`, `consolidation.py`, `provider_config.py`)

`ai-memory serve` runs a single bounded daemon thread (`BackgroundWorker`) that recovers abandoned leases on startup, reconciles manual Obsidian edits every 15 seconds, and processes queued SQLite jobs (`pending` / `retry_wait`) sequentially with 120-second leases and bounded retries:

- **Document Ingestion & Extraction (`extract_document`):** `ingest_document` stores the original binary (≤ 25 MiB) untouched under `records/attachments/` and creates a companion Markdown note. The worker extracts page-referenced text for plain-text files and PDFs (`pdftotext`/`pdfinfo`, 30s timeout) with automatic scanned-PDF OCR fallback (`pdftoppm` + `tesseract`, up to 20 pages), caching results in `runtime/extractions/` and updating the note through `MutationJournal`.
- **Session Consolidation (`consolidate_session`):** Closing a session via `end_session` enqueues consolidation against the replaceable `ConsolidationProvider` protocol:
  - **Default (`stub`):** `StubConsolidationProvider` runs offline with zero network calls, resolving relative time windows (`today`, `this week`, `this weekend`) into `valid_from`/`valid_until` bounds for temporary `state` memories and routing assistant suggestions to `inbox` task proposals.
  - **Opt-in (`gemini`):** `ScopedProvider` routes only explicitly listed non-wildcard scopes (`AI_MEMORY_EXTERNAL_SCOPES`) to `GeminiConsolidationProvider`, requiring an explicit `AI_MEMORY_GEMINI_MODEL` and an owner-only (`0600`) API key file located outside both `AI_MEMORY_HOME` and the Git repository (`AI_MEMORY_GEMINI_KEY_FILE`). All other scopes stay offline on the deterministic stub.

---

## Interfaces & Tool Reference

### MCP Tools (`mcp_server.py` · Protocol `2025-03-26`)

| Category | Tools (29 Total) | Purpose |
| :--- | :--- | :--- |
| **Context, Answering & Discovery** | `open_context`, `answer_memory`, `catalog_page`, `search_memory`, `read_page`, `read_records`, `read_document` | Compact startup map, local-first/gated-Gemini cited answering, paginated search, and bounded record/document reads |
| **Session Capture** | `start_session`, `append_events`, `end_session` | Tracked capture sessions with explicit `capture_coverage`, verbatim event logging (`evt_*`), and background consolidation |
| **Memories & Tasks** | `create_memory`, `update_memory`, `create_task`, `update_task` | Sourced record creation and revision-locked updates with epistemic & task state-machine enforcement |
| **Documents, Sync & Lifecycle** | `ingest_document`, `sync_document`, `archive_record`, `forget_record` | Binary document ingestion, idempotent `(scope_id, source_key)` file sync, reversible archiving, and permanent forgetting |
| **Dynamic Areas & Telemetry** | `list_areas`, `register_area`, `usage_metrics` | Inspect/register vault areas and query owner-only aggregate usage metrics & retention compaction |
| **Scoped Vault FS** | `vault_list`, `vault_read`, `vault_write`, `vault_mkdir`, `vault_move`, `vault_copy`, `vault_remove`, `vault_rmdir` | Safe, scoped Obsidian Markdown browsing and editing without OS shell access |

### HTTP Endpoints (`http_server.py` · Default `127.0.0.1:8765`)

| Method & Path | Auth | Description |
| :--- | :--- | :--- |
| `GET /health` | None (loopback) | Service status, record/event/job counts, disk free bytes, repair-required mutations |
| `GET /`, `/tui`, `/ui/app.js`, `/ui/style.css` | Localhost CSP | Built-in Vault Terminal web UI |
| `POST /mcp` | Bearer / UI Cookie | MCP JSON-RPC 2.0 Streamable HTTP endpoint (`initialize`, `ping`, `tools/list`, `tools/call`) |
| `POST /v1/ops` | Bearer / UI Cookie | Direct structured operation dispatch (`{operation, input, context_id, idempotency_key}`) |
| `POST /v1/ui/ticket` | Bearer token | Issue a single-use 60s browser login ticket |
| `POST /v1/ui/login` | Ticket + Origin | Exchange ticket for `HttpOnly; SameSite=Strict` session cookie |
| `POST /v1/ui/session`, `/v1/ui/logout` | UI Cookie + Origin | Inspect active UI session identity or revoke session cookie |

### CLI Commands (`cli.py` · `ai-memory`)

| Command | Description |
| :--- | :--- |
| `ai-memory init-vault [--overwrite-policy]` | Initialize `AI_MEMORY_HOME`, schemas, default areas, and rebuild index/views |
| `ai-memory create-token --label L --scopes S [--read-only] [--allow-forget]` | Mint a scoped bearer token (printed once; stored hashed) |
| `ai-memory serve [--host 127.0.0.1] [--port 8765]` | Run loopback HTTP + MCP server with `BackgroundWorker` |
| `ai-memory mcp-stdio [--token-env AI_MEMORY_TOKEN]` | Run direct local MCP JSON-RPC 2.0 over stdin/stdout |
| `ai-memory rebuild-index` | Rebuild SQLite WAL + FTS5 index from vault Markdown |
| `ai-memory reconcile` | Reconcile manual Obsidian edits and new notes into SQLite |
| `ai-memory run-worker` | Process all pending extraction and consolidation jobs once |
| `ai-memory recover` / `health` | Run startup journal recovery / print service health JSON |
| `ai-memory list-areas` / `add-area <slug>` | Inspect or register top-level vault areas and subfolders |

---

## Repository Structure

```text
AI-Memory/
├── src/ai_memory/
│   ├── core.py                 # MemoryCore unified dispatcher & business logic
│   ├── mcp_server.py           # MCP JSON-RPC 2.0 adapter & 29 tool schemas
│   ├── http_server.py          # Loopback ThreadingHTTPServer (/mcp, /v1/ops, /health, /tui)
│   ├── cli.py                  # `ai-memory` administration & serving CLI
│   ├── access.py               # Hashed bearer tokens, scope intersection, authorization
│   ├── ui_auth.py              # Single-use browser tickets, HttpOnly sessions, Origin checks
│   ├── scopes.py               # AreaRegistry & hierarchical scope validation
│   ├── catalog.py              # Short-description extraction, ranking weights, byte budgeting
│   ├── catalog_service.py      # Scope-first startup catalog & keyset-paginated catalog_page
│   ├── answering.py            # LocalExtractiveAnswerProvider, GeminiAnswerProvider, citation verification
│   ├── views.py                # Compact/expanded bootstrap packet assembly & derived SUMMARY.md
│   ├── index.py                # SQLite WAL + FTS5 schema, source_key index, operation_metrics, job queue
│   ├── journal.py              # Crash-safe MutationJournal, flock boundary, revision store
│   ├── storage.py              # Atomic fsync+replace writes, vault path mapping, path guards
│   ├── frontmatter.py          # YAML frontmatter parser, canonical renderer, SHA-256 hashing
│   ├── schemas.py              # JSON Schema loader & validator
│   ├── tasks.py                # Task state machine, cycle detector, TODAY.md / TASKS.md views
│   ├── documents.py            # Bounded text/PDF/OCR extraction, cache reader, source_key & attachment revisions
│   ├── consolidation.py        # ConsolidationProvider protocol, offline stub & Gemini adapter
│   ├── provider_config.py      # Separate consolidation & answer provider loaders with scope gates
│   ├── worker.py               # Single bounded BackgroundWorker thread
│   ├── vault_terminal.py       # Scoped Markdown vault filesystem operations
│   ├── bootstrap.py            # Vault & policy initialization from bootstrap/
│   ├── config.py / ids.py / errors.py
│   └── web/                    # Dark-theme browser Vault TUI (index.html, app.js, style.css)
├── docs/
│   └── ADR-001-retrieval-and-lstm-skill.md
├── skills/mnemo/               # Mnemo portable memory skill (SKILL.md, references/, templates/, scripts/sync_manifest.py)
├── schemas/                    # 6 JSON Schemas (document, event, memory, project, session, task)
├── bootstrap/                  # Default vault rules, templates, PROFILE.md, START-HERE.md, indexes
├── scripts/
│   ├── mcp_client.py           # SSH-launched stdio bridge -> loopback /mcp (never prints tokens)
│   ├── benchmark_retrieval.py  # Synthetic retrieval profile size/latency benchmark
│   ├── backup_memory.py        # flock-locked consistent SQLite + vault tar.gz snapshot
│   ├── deploy_host.py          # Immutable release verifier, test runner, systemd activation
│   ├── deploy-remote.ps1       # Windows-to-Linux immutable release publisher
│   ├── issue_ui_ticket.py      # Host-side single-use browser TUI ticket issuer
│   └── open-terminal.ps1 / close-terminal.ps1
└── tests/                      # 72 automated test cases across 8 suites
```

---

## Quick Start

### Local Development & Test Suite

Requires **Python 3.12+** (only runtime dependencies are `PyYAML` and `jsonschema`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Run the test suite
pytest -q
```

### Initialize & Run Locally

```bash
export AI_MEMORY_HOME="$HOME/memory-home"
export AI_MEMORY_TIMEZONE="Asia/Kolkata"

# 1. Initialize vault, schemas, and default areas
ai-memory init-vault

# 2. Mint scoped bearer tokens (save each printed token outside the vault with chmod 600)
ai-memory create-token --label owner --scopes "*" --allow-forget
ai-memory create-token --label work --scopes shared,work
ai-memory create-token --label personal --scopes shared,personal

# 3. Start the loopback service + background worker
ai-memory serve --host 127.0.0.1 --port 8765
curl -fsS http://127.0.0.1:8765/health
```

### Connecting AI Harnesses Over SSH Stdio Bridge

For dedicated Linux hosts running `ai-memory.service` on `127.0.0.1:8765` (with host-side tokens in `~/.config/ai-memory/clients/<profile>.token`), add the following to your MCP client config (e.g., `~/.gemini/config/mcp_config.json` for Antigravity):

```json
{
  "mcpServers": {
    "ai-memory": {
      "command": "ssh",
      "args": [
        "-o",
        "BatchMode=yes",
        "<your-ssh-host-alias>",
        "/home/<user>/Projects/ai-memory/.venv/bin/python",
        "/home/<user>/.local/share/ai-memory/current/scripts/mcp_client.py",
        "--profile",
        "owner"
      ]
    }
  }
}
```

### Using the `mnemo` Skill & Syncing Chats

`skills/mnemo/` (**Mnemo**) is a portable agent skill that maintains structured local Markdown domain folders under `~/Documents/<domain>/` (`cell_state.md`, `hidden_state.md`, `plans/*.md`, `logs/YYYY-MM.md`, `archive/forget_gate.md`) and syncs only changed files to `ai-memory` via `sync_document` whenever MCP is available.

#### 1. Install the Skill (Symlink So It Stays Updated With Git)
- **Antigravity (all workspaces on this machine):**
  ```bash
  mkdir -p ~/.gemini/config/skills
  ln -sfn /path/to/AI-Memory/skills/mnemo ~/.gemini/config/skills/mnemo
  ```
- **Codex CLI / Cursor:**
  ```bash
  mkdir -p ~/.agents/skills
  ln -sfn /path/to/AI-Memory/skills/mnemo ~/.agents/skills/mnemo
  ```

#### 2. Sync Any Chat to Your Memory Host (`ghostshell`)
- **Direct chat sync (memories & tasks via MCP):**
  > Use the `ai-memory` MCP to save our key facts, decisions, state, and tasks from this chat under the `personal` (or `work` / `shared`) scope. Follow `open_context` → `start_session` → `append_events` → `create_memory`/`create_task` → `end_session`.
- **Mnemo local folder + incremental file sync (with `mnemo` installed):**
  > Use the `mnemo` skill with `memory_root: ~/Documents`, `domain: fitness-agent` *(or `career-agent`, etc.)*, `scope_id: personal`, `sync_mode: manual`. Save all domain memory documents under `~/Documents/<domain>/` on this machine (without scanning unrelated files in `~/Documents`), and sync changed files to `ai-memory` via `sync_document` whenever MCP is available.
- **Read it back from another agent or machine:**
  > Use `ai-memory`. Call `open_context`, then use `answer_memory` to summarize my current `<domain>` plan, goals, and recent progress with citations.

### Backups & Immutable Releases

- **Consistent Backups (`scripts/backup_memory.py`):** Acquires `runtime/write.lock`, takes an online `sqlite3.backup()` snapshot, rejects symlinks, and atomically writes an owner-only (`0700`/`0600`) `.tar.gz` archive outside `AI_MEMORY_HOME`.
- **Immutable Host Releases (`scripts/deploy_host.py`):** Verifies bundle SHA-256, extracts to `~/.local/share/ai-memory/releases/<sha20>`, runs `pip check` and the full `pytest` suite in isolation, snapshots data, atomically swaps the `current` symlink, restarts `ai-memory.service`, and verifies health.

See [DEPLOYMENT-GUIDE.md](./DEPLOYMENT-GUIDE.md) for full remote deployment, systemd user service setup, and rollback procedures.
