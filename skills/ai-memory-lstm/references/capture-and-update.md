# Capture, Distillation & Correction Rules

Follow this deterministic mapping so any agent using the skill writes identical categories to the same files.

## Event-to-File Mapping

| User / Conversation Signal | Primary Local Target | Secondary Target | AI Memory MCP Rule |
| :--- | :--- | :--- | :--- |
| **Durable personal/project fact or constraint** (e.g., allergy, hardware spec, career goal) | `logs/YYYY-MM.md` | `state/cell_state.md` | `create_memory(type="fact" \| "preference", origin="explicit_user_statement")` |
| **Temporary state, symptom, or experiment** (e.g., "trying Go this weekend", "mild knee soreness today") | `logs/YYYY-MM.md` | `state/hidden_state.md` | `create_memory(type="state", valid_from/valid_until)` — **never** `preference` or `cell_state.md` |
| **Accepted plan or architecture decision** | `logs/YYYY-MM.md` | `plans/<topic>.md` (Accepted) + `state/cell_state.md` if long-term | `create_memory(type="decision", status="current", origin="explicit_user_statement")` |
| **Assistant suggestion or draft plan** | `plans/<topic>.md` under `## Draft Proposals` | None | `create_task(origin="assistant_proposal", proposal=true, status="inbox")` — **never** accepted `current` decision |
| **Dated progress / workout / check-in** | `logs/YYYY-MM.md` | Refresh latest summary in `state/hidden_state.md` | Capture verbatim in `append_events`; sync changed logs/state at checkpoint |
| **Actionable user task / reminder** | `logs/YYYY-MM.md` | `state/hidden_state.md` (Near-Term Priorities) | `create_task(origin="explicit_user_statement", status="next")` |
| **User correction / supersession** | `logs/YYYY-MM.md` (append correction) | Update active file + record superseded note in `archive/forget_gate.md` | `update_memory` / `create_memory` with `supersedes` relation; never silently erase history |
| **Small talk / no durable signal** | No file write | No file write | No write needed |

## Preservation & Editing Discipline

1. **Never overwrite user-authored sections:** Patch only the targeted bullet or section; preserve custom headings and notes.
2. **Never scan outside `memory_root`:** Do not traverse `~`, `~/Documents`, or sibling folders without explicit user selection.
3. **Never silently promote drafts:** A draft stays labeled `Draft proposal` until the user explicitly approves it in a subsequent turn.
4. **Always ground durable claims:** Include the date and source event ID (`evt_*`) or log reference when updating `cell_state.md` or accepted `plans/*.md`.
