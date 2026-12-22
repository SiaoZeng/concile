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
| `workspace` | Absolute project directory. On its own this resumes the most recently updated active room in the project or starts one. |
| `room_id` | Only when the user names an existing Concile room. |

Pass both only for an intentional workspace change to the named room. Desktop shortcuts
and `concile_open` with `{}` resume the latest active room across projects. A host thread
does not identify a Concile room. Check the project in the header before sending.
Supported OpenAI hosts offer global navigation and a thread tab. Antigravity offers the
side pane and full-page sidebar tab. Local Claude Desktop can show a panel after a chat request.

After it opens, tell the user what they can do there (see below). Don't paste room contents
back into the conversation: the app result is not meant for the model.

## What users do inside a room

- New rooms start in Auto: Until Done with ∞. Agents can continue without a mention or
  request a reply from a peer. Calls may cost credits. Check access and the Next run limit.
  Human input or lack of progress can still pause a run. Existing rooms keep their settings.
- Manual sends one round. Group chat opens in parallel or in sequence as set in the room. An agent requests another reply
  with a single leading @handle. An empty queue ends group chat even at ∞.
- Provider settings show a read-only archive for rooms with earlier Work records.
  These records cannot block a run. External completion alone does not wake the chat.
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
