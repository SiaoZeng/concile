<img src="assets/logo.svg" width="56" height="56" alt="" />

# Concile: Antigravity plugin

Concile adds a **full-page "Concile" tab in the Antigravity sidebar** and an entry in the
side-pane **+** menu. In it you can run Antigravity, Codex, Claude Code, Pi, OpenCode/ACP and
Hermes side by side as seats of one local group chat.

- **MCP App:** the `concile_open` tool renders the single-file UI (SEP-1865 `ui://concile/app.html`).
- **Skill:** `skills/concile/SKILL.md` teaches the agent when and how to open Concile.
- **Runtime:** `runtime/` holds the stdlib-only Python server. The installer either symlinks it
  to your checkout or copies it there with `--copy-runtime`.
- **Data:** the database is shared across all hosts in `~/.concile` (SQLite WAL, private `0700`).

## Appearance

Choose **Providers → Room settings → Room design** for Matte (default) or Metal. System, Light and Dark in the header apply independently. After an update, rerun the plugin installer with your original flags to refresh the sidebar icon and version. Reopen Concile to load the new bundle.

## Starting a conversation

New rooms start in **Auto: Until Done** with ∞. An agent can continue without an `@` mention or ask a peer to reply. The run ends when everyone is done and no handoffs remain. Autopilot can pause for human input or lack of progress. Each call may cost credits. Check access and choose a limit under **Next run** before sending.

For one round choose **Manual**. In **Group chat**, agents reply in parallel or in sequence and can request another turn with a single leading `@handle`. Existing rooms retain their settings.

If the room contains older Work records, open the read-only **Work archive** in provider settings. Earlier entries cannot block completion. External completion alone does not restart the conversation.

## Installation

```bash
scripts/install.sh --antigravity            # symlinked runtime (recommended for a git checkout)
scripts/install.sh --antigravity --copy-runtime
scripts/install.sh --antigravity --uninstall
```

Full documentation: [README](https://github.com/SiaoZeng/concile#readme) ·
[Deutsch](https://github.com/SiaoZeng/concile/blob/main/README.de.md) ·
[繁體中文](https://github.com/SiaoZeng/concile/blob/main/README.zh-TW.md)
