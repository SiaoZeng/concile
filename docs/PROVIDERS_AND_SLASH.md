# Providers, Access Modes & Slash Commands — Concile v1.1.0

> 🌐 Languages: [English README](../README.md) · [Deutsch](../README.de.md) · [繁體中文（台灣）](../README.zh-TW.md)

---

## 1. Supported AI Providers & Verified Access-Mode Matrix

Concile enforces **fail-closed access policies**: restricted modes (`read-only`, `workspace-edit`) are ONLY permitted when the underlying provider CLI/transport enforces an actual tool/path boundary.

| Provider | Transport | `read-only` | `workspace-edit` | `full-access` / `turbo` | Highlights |
|---|---|---|---|---|---|
| **Antigravity** (`antigravity`) | `agy` CLI (`stream-json` Turn-1 warm pool) | **Verified** (`--sandbox --settings` deny rules) | Blocked *(no stdio approval bridge)* | `turbo` (default for fresh rooms) | Gemini 4 / Claude models, `--effort`, native `/goal` start, Turn-1 warm streaming pool, live `transcript.jsonl` thinking & step-indexed tool telemetry, Lean/Full MCP settings |
| **ChatGPT / Codex** (`codex`) | `codex app-server` (persistent stdio) | Blocked *(external MCP tools)* | Blocked *(external MCP tools)* | `full-access` (default for fresh rooms) | GPT-5.x / 6.x, reasoning effort, native `/goal` lifecycle (clean `usage_limited` lease release), `/compact`, `/review`, `/fork`, `/grill-me`, live `/steer`, attachments, Lean/Full MCP routing |
| **Claude Code** (`claude`) | `claude` CLI (`stream-json` + host permission bridge) | **Verified** (`--restricted --strict-mcp-config`) | **Verified** (bidirectional approval bridge) | `full-access` | Rolling aliases (`opus`/`sonnet`/`fable`/`haiku`) + `~/.claude/settings.json` / `ANTHROPIC_MODEL` auto-discovery, `--effort`, native `/goal`, `--max-budget-usd`, `--add-dir`, `--fork-session` |
| **Pi Coding Agent** (`pi`) | `pi --mode rpc` | **Verified** (`--tools read,grep,find,ls --no-mcp --no-extensions`) | Blocked *(no path jail)* | `full-access` | Dynamic RPC model discovery, persistent RPC stream, native live `/steer`, warm LRU+TTL pool |
| **OpenCode** (`opencode`) | `opencode acp` (ACP v1) | Blocked *(unbounded tools)* | Blocked *(unbounded tools)* | `full-access` | Automatic `opencode models` + ACP model discovery, dynamic `available_commands_update`, `session/request_permission` approval bridge, live `/steer` |
| **Antigravity ACP** (`acp`) | `agy acp` (ACP v1) | Blocked | Blocked | `full-access` | Capability-gated ACP v1 session, runtime `availableModels`/`configOptions` discovery, permission prompts |
| **Hermes ACP** (`hermes_acp`) | `hermes acp` (ACP v1) | Blocked | Blocked | `full-access` | Capability-gated ACP v1 session, runtime `availableModels`/`configOptions` discovery, permission prompts |
| **Hermes Agent** (`hermes`) | `hermes` CLI (optional) | Blocked *(honestly `unavailable`)* | Blocked *(honestly `unavailable`)* | `full-access` | Compact `<optgroup>` discovery over `profiles/*`, custom `providers:` in `config.yaml`, and `provider_models_cache.json` (`mtime`-reactive), `--provider`, `--model`, `--reasoning` |

> **Provider = CLI Harness, `@handle` = Selected Model:** Changing a seat's Provider or Model automatically updates its `@handle` (e.g. `@neon`, `@carbon`, `@gpt-6.2-astra`, `@qwen3.8-flash-next`, collision-safe `-2`/`-3`) while keeping the CLI badge visible across cards, mention chips, and transcript headers. Click any idle `@handle` to rename it manually (clear to re-enable model auto-sync); active runs, goals, workflows, approvals, and worktrees lock the seat cleanly (`🔒`). Model cards auto-sync in the UI whenever CLI background refreshes finish or local Hermes/Claude configs change (`catalog_revision`).

> **Default Fresh Room Behavior:** A newly created room (`create_room` / `open_room`) starts ready-to-run in **`Turbo / Full-Access`** (`antigravity: turbo`, `codex`/`claude`/`hermes`: `full-access`, zero blocked seats; existing rooms preserve their saved modes). Switching a room or seat to `read-only` or `workspace-edit` remains strictly fail-closed: **Antigravity**, **Claude Code**, and **Pi** run in verified `read-only`, while unverified modes stay blocked with a **1-click unlock button** and **provider-switch auto-heal**.

### 1.1 OpenAI-compatible HTTP endpoints (`openai_http`)

Local or remote servers that speak the OpenAI chat-completions API (llama.cpp `llama-server`, MLX servers, Ollama, vLLM, LM Studio, hosted gateways) run as seats through the `openai_http` driver. There is no default instance: create one per endpoint with the app dispatch action `instance_action` (`save`), then give a seat `provider: "openai_http"` and `instance: "<id>"`.

```json
{"action": "instance_action", "subaction": "save", "instance_id": "local-llm", "driver": "openai_http",
 "label": "Local LLM", "config": {"base_url": "http://127.0.0.1:8013/v1", "default_model": "",
 "api_key_ref": "env:LOCAL_LLM_KEY", "headers": {}, "allow_insecure_http": false, "connect_timeout_s": 10}}
```

| Config key | Meaning |
|---|---|
| `base_url` (required) | API root; requests go to `<base_url>/models` and `<base_url>/chat/completions`. `https`, or plain `http` for loopback hosts only (`localhost`, `127.0.0.0/8`, `::1`). No credentials, query or fragment. |
| `api_key_ref` | Optional secret **reference** (`env:NAME` or `keychain:SERVICE:ACCOUNT`), resolved when the instance is bound and sent only as `Authorization: Bearer …`. Literal keys are refused; an unresolvable reference makes the instance unavailable. |
| `default_model` | Model when the seat names none; otherwise the first model of `GET /models`. |
| `headers` | Extra non-secret headers; credential-like names (`Authorization`, `*-Key`, `*Token*`, `Cookie`, …) and headers Concile sets are refused. |
| `allow_insecure_http` | Explicit opt-in for plain `http` to a non-loopback host (e.g. a LAN GPU box without TLS): the prompt and the bearer key then cross the network unencrypted. |
| `connect_timeout_s` | Connect timeout (1–120 s, default 10), also the read bound of the model listing. |

- **Read-only by construction:** the endpoint gets no tools, so it never reads or writes the workspace. Every configured mode runs with the effective mode `read-only` (never blocked, never escalated).
- **Context:** no server-side session; each turn sends the room projection (full transcript within the projection budget) as one `user` message.
- **Streaming:** `stream: true` with `stream_options.include_usage`; `delta.content` streams the answer, `delta.reasoning_content` / `delta.reasoning` the thinking; usage comes from the final chunk (or the JSON body of a server that does not stream).
- **Stop** closes the HTTP connection (no native steer, fork, compaction or durable goal). Total/idle/progress deadlines apply as for the CLI providers.
- **Failures:** HTTP 429 → `usage_limit` with `Retry-After` as `reset_at`; 401/403 → code `auth`; 5xx, 408/409/425 and network errors are retryable.
- The connection ignores environment proxies and never follows redirects, so the key and the prompt only reach the configured host.

---

## 2. Multi-Seat Routing & Consensus

- **Broadcast (no `@mention`):** Sent to all enabled seats in the room; every seat contributes to the shared room history.
- **Targeted (`@codex`, `@antigravity`, `@claude`, `@pi`, etc.):** Only addressed seats reply, while the Q&A remains visible to all peers on their next turn.
- **Consensus Rounds (`/discuss` or Discuss button):** Runs a structured peer-discussion round over prior answers with automatic dissent detection.
- **Parallel Multi-Seat Execution & Opt-In Serial Mode:** Enabled seats run in parallel by default in both `chat` and `/discuss` (respecting active exclusive workspace leases from other runs); toggle `Serial` per room for strict sequential writes on a shared workspace, or enable `/worktree enable` to give each writer an isolated detached Git worktree.

---

## 3. Complete Slash Command Families

Concile uses a unified declarative command registry (`concile/slash_commands.py`) with 4 execution kinds (`native`, `concile`, `prompt_template`, `native_ui_only`) plus collision-safe workspace skill discovery (`.agents/skills`, `.claude/skills`, `.codex/skills`, `~/.hermes/skills`).

| Category | Commands | Notes |
|---|---|---|
| **Long-Horizon Goals** | `/goal <objective>`, `/goal status`, `/goal pause`, `/goal resume`, `/goal budget ...`, `/goal clear` | Durable goal ledger with lease fencing, budget enforcement, pre-send serial warning for shared folders (suggesting `/worktree enable` for parallel writers), and restart reconciliation. Codex supports full native lifecycle; Claude receives isolated authorized objective; AGY supports start & status. |
| **Session & History** | `/fork [title]`, `/rewind [seq] [chat\|files]`, `/clear [@seat]`, `/compact [focus]`, `/btw <question>` | `/rewind` shows a confirmation banner with Git baseline verification; `/fork` forks Codex/Claude sessions natively; `/btw` honors leading `@mentions` only, badges live & committed replies, and never interrupts active Autopilot or goals. |
| **Control & Automation** | `/steer <hint>`, `/schedule list\|once\|cron\|pause\|resume\|delete`, `/review [uncommitted\|branch\|commit\|ultrareview]`, `/discuss`, `/stop [@seat]` | `/steer` routes natively to Codex, Pi, and OpenCode; queued seats across all providers accept pre-turn notes via targeted `@seat` messages or inline `Queue note` without workspace-lease collisions; `/schedule` uses journaled admission + conflict checks. |
| **Planning & Inspection** | `/plan [on\|off\|task]`, `/grill-me`, `/boost`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir <path>` | `/grill-me` uses Codex structured interview mode with interactive question cards; `/plan on` toggles read-only planning on verifiable seats. |
| **Git Worktrees** | `/worktree status\|create\|diff\|apply\|prune\|enable\|disable` | Detached per-seat worktrees on identical `base_commit`, SHA-256 patch preview/apply with drift protection, clean-only prune. |
| **Configuration & Discovery** | `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks` | Live inspection and per-seat updates directly from the chat composer. |
| **Structured Workflows** | `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science` | Multi-step resumable workflows with independent Verifier gate (immutable criteria) and confirmed provider handovers (`handover_confirm`). |

---

## 4. Interactive Approvals, Attachments & Scheduler

- **Bidirectional Interactions (`pending_interactions` & Cross-Room Recovery):** Supports `approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, and `handover_confirm` — all bound to exact room, seat, and policy/anchor hashes with fail-closed expiration. Pending `reconcile_confirm` recovery banners also surface across sibling rooms sharing the same canonical workspace (`workspace_recovery_interactions`, respecting isolated worktree bindings) so blocked workspaces can be resolved in-place without leaving the active room. Deterministic provider usage/rate-limit errors on durable `/goal` runs transition cleanly to `usage_limited` and release workspace/seat/session leases instead of deadlocking sibling seats.
- **Attachments (max 10 MiB/file):** Composer-scoped attachments for the next regular message. Supported images and UTF-8 text files are forwarded to authorized Codex seats; unsupported MIME types or recipients are rejected before provider invocation.
- **Durable Scheduler:** Every due one-shot (`once`) or `cron` schedule gets a persisted execution ID before dispatch, checks budget/policy/provider conflicts at admission, and transitions cleanly to terminal status.
