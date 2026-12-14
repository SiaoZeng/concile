---
name: concile
description: Open and drive Concile, the local multi-provider AI group chat (Antigravity, Codex, Claude Code, Pi, OpenCode/ACP, Hermes) as an interactive MCP App. Use when the user asks to open Concile, wants several AI models or agents to answer, review or discuss the same task side by side, wants a cross-model code review or consensus round, or mentions /discuss, /goal, /btw or seat @mentions in a Concile room. Don't use for single-model chat or to simulate other providers' answers in text.
---

# Concile: multi-provider group chat

Concile runs several AI coding agents as **seats** in one synchronized room on a local workspace.
The interactive UI (an MCP App) handles providers, models, thinking effort, access modes, and
chat turns. Your job is to open it in the right workspace and room, not to imitate it.

## Open it

Call the MCP tool **`concile_open`**:

| Argument | When to pass it |
|---|---|
| `workspace` | Absolute path of the project the user is working on (usually the active workspace). Omit it to reuse the last room. |
| `room_id` | Only when the user names an existing Concile room. |

Both arguments are optional. Calling `concile_open` with `{}` opens the default view, just as
the sidebar entrypoint does. In Antigravity the app opens in the side pane or as the full-page
**Concile** sidebar tab, and calling the tool again updates the open pane.

After it opens, tell the user what they can do there (see below). Don't paste room contents
back into the conversation: the app result is not meant for the model.

## What users do inside a room

- New rooms use group chat. A plain message lets all enabled seats answer in order. Everyone
  can read the conversation. An exact leading @handle selects a speaker. An agent can call a
  peer with one leading @handle. A later mention or @user starts no agent. Calls may cost credits.
  New rooms start at ∞. An empty queue ends the exchange. Existing rooms retain their settings.
- Choose Manual for one round or Auto: Until Done for Autopilot. Next run sets the maximum
  rounds. At ∞ Autopilot can still pause for work, human input or lack of progress.
- Work appears in the header for open items and in provider settings otherwise. Opening it
  costs no credits. An external job finishing alone does not restart the conversation.
- `/discuss <topic>`: a structured peer-review round with dissent detection.
- `/goal <objective>`: a durable, budgeted goal for a seat (`/goal status|pause|resume|clear`).
- `/btw <question>`: a quick side question. It runs as a concurrent sidecar only on seats that
  **enforce** read-only; on other seats it queues behind the running turn.
- `/steer <text>`: live guidance for a running seat (on providers that support steering).
- `/stop [@seat]`, `/compact`, `/model`, `/effort`, `/mode`, `/schedule`, `/worktree`, `/diff`.
- The room toolbar sets access mode (read-only, workspace-edit, full-access/turbo), Serial vs.
  parallel writers where applicable, and the Lean vs. Full MCP profile.

## Rules

- **Never call Concile from inside a Concile seat.** Child seats run with `CONCILE_CHILD_SEAT=1`,
  and the server there is a passive stub with no tools.
- **Never claim a provider replied** unless the user saw the answer in the Concile UI.
- **Prefer least privilege.** Suggest read-only or workspace-edit unless the user explicitly wants
  full access; the UI asks before it raises permissions.
- **Unhealthy worker:** Concile runs a detached single-owner worker per data directory. If the
  app reports the worker as unavailable or stale, the user can run
  `python3 <concile>/concile_server.py --status` and then `--shutdown`. The next
  `concile_open` starts a fresh worker.
