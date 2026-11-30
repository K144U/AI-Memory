# LSTM Memory Folder Layout

Each tracked domain lives under a user-selected `memory_root` so it remains 100% human-readable and usable independently of AI Memory:

```text
<memory_root>/<domain>/
├── README.md                 # Domain overview, file roles, update rules, scope & sync mode
├── state/
│   ├── cell_state.md         # Long-term durable facts, goals, constraints, milestones
│   └── hidden_state.md       # Short-term active phase, current status, near-term focus, risks
├── plans/
│   └── <topic>.md            # Accepted plans + clearly marked Draft proposals
├── logs/
│   └── YYYY-MM.md            # Append-only dated user events, check-ins, workouts, corrections
├── archive/
│   └── forget_gate.md        # Compact lessons and superseded phase summaries
└── .ai-memory-sync.json      # Local sync cache (NEVER contains tokens or secrets)
```

## File Roles & Boundaries

| File | Write Policy | What Belongs Here | What Does NOT Belong Here |
| :--- | :--- | :--- | :--- |
| `state/cell_state.md` | Selective update | Stable, sourced facts, long-term goals, durable constraints, milestones | Temporary experiments, fleeting symptoms, unconfirmed guesses |
| `state/hidden_state.md` | Active refresh | Current phase, latest status, this week's priorities, active blockers/recovery state | Full raw transcripts, permanent historical archive |
| `plans/<topic>.md` | Section update | User-accepted plans; unaccepted assistant suggestions under `## Draft Proposals` | Silently promoted assistant suggestions |
| `logs/YYYY-MM.md` | **Append-only** | Dated verbatim/concise check-ins, workouts, decisions, corrections with source refs | Deleting or rewriting prior entries |
| `archive/forget_gate.md` | Append/compact | Distilled lessons, superseded phases, retired constraints with dates | Raw secrets or erased source history |
| `.ai-memory-sync.json` | Machine cache | `source_key -> {sha256, document_id, revision, last_synced_at}` | Bearer tokens, API keys, absolute host secrets |

## Formatting Conventions

- Use plain UTF-8 Markdown.
- Include `Last Updated: YYYY-MM-DD`, `Scope: <scope_id>`, and `Status` headers at the top of state/plan files.
- Cite source references (`evt_*` or `log:YYYY-MM-DD`) beside durable facts and accepted decisions.
- Never place tokens, credentials, or private keys inside `<memory_root>/<domain>/`.
