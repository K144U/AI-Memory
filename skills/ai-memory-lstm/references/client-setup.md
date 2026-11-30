# Client Setup & Platform Integration

The memory rules in `SKILL.md` are platform-neutral. Use the platform-specific steps below to install the skill and connect your harness to AI Memory.

## 1. Install the Skill

### Antigravity (Global or Workspace)
- **Global (all projects):** Copy or symlink `skills/ai-memory-lstm` into `~/.gemini/config/skills/ai-memory-lstm`.
- **Workspace-only:** Copy or symlink `skills/ai-memory-lstm` into `<repo>/.agents/skills/ai-memory-lstm`.

### Codex CLI / Cursor
- Copy or symlink `skills/ai-memory-lstm` into `~/.agents/skills/ai-memory-lstm` (or `<repo>/.agents/skills/ai-memory-lstm`).

### Claude Desktop / Other MCP Clients
- Include the instructions from `SKILL.md` in your project instructions / custom system prompt and connect the `ai-memory` MCP server.

## 2. Connect the `ai-memory` MCP Server

Configure a scoped profile (`owner`, `work`, or `personal`) via the SSH stdio bridge (tokens stay on the memory host):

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
        "personal"
      ]
    }
  }
}
```

## 3. Configure Your Local LSTM Domain

1. All LSTM domain folders default to **that machine's `~/Documents/<domain>/`** (for example, `~/Documents/fitness-agent/` or `~/Documents/career-agent/`). Only that dedicated domain folder is managed — unrelated files in `~/Documents` are never scanned or uploaded.
2. Copy the starter files from `templates/` into `~/Documents/<domain>/`:
   - `state/cell_state.md`
   - `state/hidden_state.md`
   - `plans/<topic>.md`
   - `logs/YYYY-MM.md`
   - `archive/forget_gate.md`
3. Start in `sync_mode: manual` and sync changed files to `ai-memory` via `sync_document` whenever MCP is available on that machine before opting a domain into `sync_mode: auto_on_checkpoint`. If MCP is offline or unavailable, local edits stay safely in `~/Documents/<domain>/` until the next sync.
