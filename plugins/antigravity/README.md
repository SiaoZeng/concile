# Concile: Antigravity plugin

Concile adds a **full-page "Concile" tab in the Antigravity sidebar** and an entry in the
side-pane **+** menu. In it you can run Antigravity, Codex, Claude Code, Pi, OpenCode/ACP and
Hermes side by side as seats of one local group chat.

- **MCP App:** the `concile_open` tool renders the single-file UI (SEP-1865 `ui://concile/app.html`).
- **Skill:** `skills/concile/SKILL.md` teaches the agent when and how to open Concile.
- **Runtime:** `runtime/` holds the stdlib-only Python server. The installer either symlinks it
  to your checkout or copies it there with `--copy-runtime`.
- **Data:** the database is shared across all hosts in `~/.concile` (SQLite WAL, private `0700`).

## Starting a conversation

New rooms use **Group chat** with ∞. An agent requests an extra reply by starting its message with one peer's exact `@handle`. An empty queue ends the conversation. Choose **Manual** for one round or **Auto: Until Done** for Autopilot. **Next run** limits rounds. Open work or a decision can still pause Autopilot at ∞.

**Work** is in the header when there are open entries and in provider settings otherwise. Opening the list costs nothing. External completion alone does not restart the conversation.

## Installation

```bash
scripts/install.sh --antigravity            # symlinked runtime (recommended for a git checkout)
scripts/install.sh --antigravity --copy-runtime
scripts/install.sh --antigravity --uninstall
```

Full documentation: [README](https://github.com/SiaoZeng/concile#readme) ·
[Deutsch](https://github.com/SiaoZeng/concile/blob/main/README.de.md) ·
[繁體中文](https://github.com/SiaoZeng/concile/blob/main/README.zh-TW.md)
