<div align="center">

<img src="concile/logo.svg" width="76" height="76" alt="" />

# Concile

**Standalone Multi-Provider AI Group Chat & Consensus Workspace**  
for **Google Antigravity**, **ChatGPT / Codex Desktop**, **Claude Desktop**, and **Hermes Desktop / CLI**

[![Version](https://img.shields.io/badge/version-1.7.0-1A73E8)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.9%2B%20stdlib%20only-3776AB)](#)
[![Protocol](https://img.shields.io/badge/MCP%20Apps-SEP--1865-00A86B)](#)
[![UI Bundle](https://img.shields.io/badge/UI%20bundle-518.9%20KiB%20CSP--safe-orange)](docs/ARCHITECTURE.md#8-frontend-uisrc)
[![CI](https://github.com/SiaoZeng/concile/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SiaoZeng/concile/actions/workflows/ci.yml)

<p>
  <strong>🌐 English</strong> ·
  <a href="README.de.md">Deutsch</a> ·
  <a href="README.zh-TW.md">繁體中文（台灣）</a>
</p>

</div>

---

## Overview

**Concile** lets you run **Antigravity**, **ChatGPT / Codex**, **Claude Code**, **Pi Coding Agent**, **OpenCode (ACP)**, **Antigravity/Hermes ACP**, **Hermes Agent**, your own **ACP agents** and **OpenAI-compatible HTTP endpoints** (local or remote) side by side inside a single synchronized group-chat room on your local workspace.

![Sample group chat in Matte with the activity panel open](docs/images/room-matte.png)

**[Open Concile on desktop](docs/desktop-entrypoints.md)** from the sidebar or a thread tab where supported. In Claude Desktop, ask Claude to open Concile. The local app can appear beside your chat. Check the project in the header before sending. Desktop shortcuts open the most recently updated active room across projects.

Click a local `file://` link to see the full path, then choose **Copy** or **Open**. Dragging selects the text. On the Mac running Concile, **Open** sends saved links inside the room’s project to Safari (HTML), QuickTime Player (video), TextEdit (text or Markdown) or Preview (PDF or images). Only open HTML you trust.

### Which mode should I use?

| Mode | What happens after I send? |
|---|---|
| **Auto: Until Done** (default) | An agent can continue its own task without an `@` mention or ask a peer for a reply. The run ends when all participants finish and no requests remain. Human input or stalled progress can pause it. |
| **Group chat** | Active agents reply in parallel or in sequence. Start with an exact `@handle` to choose the recipient. A reply starting with one peer address requests another turn. Once the queue is empty the chat goes idle, even at ∞. |
| **Manual** | The selected agents answer for one round. |

In the agent settings, choose **Parallel** for independent tasks. Each selected agent starts from the same question. In Group chat, a leading peer request is delivered after the round and can cost another call. Choose **Serial** when agents need earlier replies or edit the same files. Parallel execution does not isolate edits in a shared folder.

**Live handoffs.** In **Until Done** with two or more agents in parallel chat, an agent can send a standalone line such as `[CONCILE_STATUS status=handoff to=@astra reason="Review the migration"]` while still writing. Use the exact enabled handle. A free agent can start immediately. A busy agent receives pending requests together on its next turn. Chat shows the request and confirms when its provider accepts the context. Delivery does not guarantee an answer. Live requests can incur charges and count toward the round limit. Duplicate markers and immediate bounce-backs are suppressed; Stop ends pending live handoffs cleanly.

New Group chat messages wait in room order. The current round finishes before the next message starts. A new message takes priority over further automatic handoffs. The composer shows when a targeted message will instead guide a waiting or active agent.

**Next run** sets a maximum. Choose ∞ (the new room default), 3, 6, 12, 30, 60 or 120 rounds. Group chat also offers 1. The room remembers both settings across clients. Each model call may cost credits. Use Stop to end a chain of replies.

Existing rooms keep their settings. Check the mode and access level before sending. Each automatic follow-up uses the selected agents’ permissions. For a single reply from each selected agent, choose Manual. See [examples and recovery](docs/GROUP-CHAT.md).

When Auto pauses, choose **Reply** to edit your message and check the recipients. Only **Send** starts the next run. A peer can pass a question back even when its own part is done.

### Features

- Choose **System**, **Light** or **Dark** beside the language switch. System follows the host theme when available and otherwise uses the operating system. The browser saves your preference locally when permitted.
- Under **Providers → Room settings → Room design**, choose **Matte** (default) or **Metal**. The design is shared across clients using the same Concile database. Light and dark mode remain independent.
- Switch between **Chat** and **Split** without losing your draft. **Activity** shows waiting seats, their reported context and effective access where known. **Providers** opens the seat list, instances and room settings. Expand a row to edit it. Review the model and access before enabling a newly added seat.
- Pick recipients with **@**. The send button reflects the current route. Choose the conversation mode and round limit above the transcript. Use the control on an individual response to steer or stop just that seat.
- **Single-Layer Anti-Recursion & Lean MCP Diet:** `concile` MCP lives strictly on the host layer (`CONCILE_CHILD_SEAT=1` prevents child seats from spawning recursive Concile servers), and rooms default to `Lean MCPs` (toggleable to `Full MCPs` per room) with quick room-wide Effort & `/compact` controls.
- **Shared Cross-Host State:** All desktop hosts share one local SQLite WAL database (`~/.concile/concile.db`, created empty on first launch) through a user-private single-owner worker (`~/.concile/run/worker.sock`, `0700`/`0600`).
- **Zero External Python Runtime Dependencies:** Runs cleanly on pure **Python 3.9+ stdlib** and ships a pre-built, single-file, zero-network UI (`ui/dist/concile.html`, strict CSP `default-src 'none'`).
- **Context management** includes native auto-compaction for long sessions. Codex defaults to [hybrid compaction](docs/compaction-strategies.md). Concile checks the thread before sending waiting input and follows active native goals.
- Rooms with older records show a read-only **Work archive** in provider settings. Archived entries cannot pause a run. Finishing an external process alone does not restart an idle conversation.
- **Model context** — Set the requested Codex window, an Antigravity ACP budget and [automatic compaction thresholds](docs/compaction-strategies.md) by provider instance and model. When both model and window are specified, Concile checks the model ID with the active Codex server before sending. The context indicator shows the last window reported by the provider.
- Interactive ACP Autopilot turns warn after five quiet minutes and pause after fifteen without progress. Active tools and pending approvals are exempt. Set `CONCILE_IDLE_TIMEOUT=0` to allow extended silence.
- When a seat explicitly requests discussion or hands work to a busy peer in a different round, Autopilot tries live steering where supported. After 15 minutes it reports the delay or lets the requester take one independent step within the round limit. The busy turn keeps running. Set `CONCILE_AUTOPILOT_DISCUSS_WAIT_S=0` to disable this deadline.
- **Built-in Live Multilingual UI (`EN` / `DE` / `zh-TW`):** Instant language switching in the header (`EN` / `DE` / `繁中`), via `?lang=en|de|zh-TW`, Hermes `/concile lang <locale>`, or `CONCILE_LANG`.

---

## What's new in 1.7.0

- **Working together:** An agent can hand work to a peer while it is still writing. Live handoffs have no session cap, and new rooms start without a round limit. Stop still ends a run. Existing rooms keep their saved limit.
- **Access in worktrees:** Seats keep the access you selected. A worktree separates files but is not a sandbox. [Security](SECURITY.md)
- **Calmer chat:** Old progress notes disappear once newer messages follow. Requests, errors and questions stay visible.
- **Team templates:** Export seats and settings from the room menu without history or local paths.

Antigravity now needs CLI 1.5.28 or later. [All changes](CHANGELOG.md#170--2027-01-03)

## What's new in 1.6.0

**Matte** uses solid burgundy and gold. **Metal** adds a lacquered header, gold highlights and geometric details. [See Metal in room settings](docs/images/room-metal.png). Your room keeps the same design when you switch hosts. System, Light and Dark follow your local preference.

Use **Providers** to review seats and access. The original provider icons are embedded in the app and work offline. The sidebar, app icon and plugin manifests now share the same Concile mark. [Update an existing installation](docs/INSTALLATION.md#updating-the-desktop-plugins) or [check CLI compatibility](docs/PROVIDERS_AND_SLASH.md#cli-compatibility-checks).

## Search, export and other tools

- **Full-text search:** `Ctrl+K` (`Cmd+K` on macOS) or the ⌕ button searches this chat or all chats, with highlighted snippets; substring matching also finds words inside German compounds and Chinese text.
- **Room export & import:** export a chat as a JSON document from the room menu (sent in chunks, so hosts that cap tool results at 1 MiB still export rooms up to 8 MiB; secrets are redacted); import it from the sidebar (⇪) as a new, **quarantined** room: every seat `read-only`, Autopilot off, no workspace (you pick one), lean MCP profile.
- **Notifications & accessibility:** in-app notices (toast and screen reader) when a turn ends or a seat waits for you, optional browser notifications from the header bell (🔔); landmarks, live regions, keyboard-operable menus, tabs and dialogs.
- **Cost dashboard & diff viewer:** the chart button in the header shows replies, tokens and reported cost per seat and per provider instance; the worktree patch preview shows per-file diffs, inline or side by side, and large files must be opened before **Apply**.
- **Provider instances:** several instances per driver (e.g. two Pi seats with different settings), **custom ACP agents** (your own command and arguments), and the **OpenAI-compatible HTTP driver** for llama.cpp, MLX, Ollama, vLLM or hosted `/v1` APIs (read-only seats). Secrets are stored only as references (`env:NAME`, `keychain:SERVICE:ACCOUNT`); environment variables that could inject code (e.g. `LD_PRELOAD`, `DYLD_*`, `NODE_OPTIONS`, `GIT_CONFIG_*`) are refused.
- **Retries & usage limits:** failed provider turns are retried per instance policy (`openai_http`: 3 attempts, honouring `Retry-After`; CLI drivers: off by default); the Autopilot stops on a usage limit reported by the provider and names the reset time when it is known.
- **Database care:** versioned schema migrations with an automatic backup first, `--backup`, `--maintenance [--vacuum]` and the opt-in `--maintenance --reredact-events`, which applies today's secret redaction to older stored messages.
- **Version badge:** the sidebar shows the running Concile version.

All changes: **[CHANGELOG.md](CHANGELOG.md)**.

---

## Quick Installation

No pre-seeded database or Python `pip install` is required — Concile initializes a fresh SQLite WAL database on first start and ships with a pre-built UI bundle (`ui/dist/concile.html`).

### 1. Clone & Install Plugins (Update-Safe)

```bash
git clone https://github.com/SiaoZeng/concile.git concile
cd concile
chmod +x scripts/install.sh

# Install for all 4 hosts (Antigravity, Codex, Claude Desktop, Hermes)
./scripts/install.sh --all --no-build
```

Install only specific hosts:

```bash
./scripts/install.sh --antigravity --no-build   # Google Antigravity Desktop
./scripts/install.sh --codex --no-build         # ChatGPT / Codex Desktop (+ ~/.codex/config.toml)
./scripts/install.sh --claude --no-build        # Claude Desktop (SEP-1865 MCP App)
./scripts/install.sh --hermes --no-build        # Hermes Desktop & CLI (/concile & concile_open)
```

> **Note:** Remove `--no-build` only if you modified `ui/src/` and have run `npm --prefix ui install`.  
> For manual MCP JSON setup, custom `CONCILE_DATA_DIR`, upgrade/rollback steps, and troubleshooting, see **[docs/INSTALLATION.md](docs/INSTALLATION.md)**.

### 2. Optional: Worker & Local Authenticated Web UI

```bash
# Run canonical worker + authenticated loopback HTTP bridge (127.0.0.1 only)
/usr/bin/python3 concile_server.py --worker --http --host 127.0.0.1 --port 8787 --data-dir ~/.concile

# Check live worker status or drain gracefully before an upgrade
/usr/bin/python3 concile_server.py --status --data-dir ~/.concile
/usr/bin/python3 concile_server.py --drain --data-dir ~/.concile

# Verified backup (safe while the worker runs); maintenance needs the worker stopped
/usr/bin/python3 concile_server.py --backup --data-dir ~/.concile
/usr/bin/python3 concile_server.py --maintenance --reredact-events --data-dir ~/.concile
```

Backups, restore, maintenance and re-redaction: [docs/INSTALLATION.md](docs/INSTALLATION.md#8-database-upgrades--backups).

See [docs/INSTALLATION.md](docs/INSTALLATION.md#5-runtime-tuning-lean-mcp-diet--parallel-mode) for `CONCILE_CODEX_MCP_ALLOWLIST`, `Lean / Full MCPs`, and per-room `Parallel / Serial` runtime tuning.

---

## Supported Providers & Access Control

New rooms start in **`Turbo / Full-Access`**. Existing rooms keep their saved modes. Switching providers preserves the requested access level. If the policy blocks that mode, the seat stays blocked until you choose a supported mode. Granting more access requires a separate edit.

- **Antigravity (`agy` CLI):** Gemini 4 / Gemini Helium / Claude models, `read-only` (stream-json sandbox rules and ACP live permissions differ), `turbo` Turn-1 warm `stream-json` pool, `--effort`, native `/goal` start (`workspace-edit` blocked without stdio approval bridge).
- **ChatGPT / Codex (`codex app-server`):** GPT-5.x / 6.x, reasoning effort, native `/goal` lifecycle (clean `usage_limited` lease release on quota limits), `/compact`, `/review`, `/fork`, `/grill-me`, live `/steer`, attachments, Lean/Full MCP override routing (`full-access`).
- **Claude Code (`claude` CLI):** [Automatic or fixed model versions and per-reply model IDs](docs/PROVIDERS_AND_SLASH.md#claude-code-models), **verified `read-only`** (`--restricted --strict-mcp-config`), **verified bidirectional `workspace-edit`** approval bridge, `full-access`, native `/goal`, `--max-budget-usd`, `--fork-session`.
- **Pi Coding Agent (`pi --mode rpc`):** **Verified `read-only`** (`--tools read,grep,find,ls --no-mcp --no-extensions`), persistent RPC stream, native live `/steer`, warm LRU+TTL pool.
- **OpenCode / Antigravity / Hermes ACP (`* acp`):** ACP v1 capability-gated sessions, dynamic command discovery, single-use `session/request_permission` approvals.
- **Hermes Agent (`hermes` CLI):** Optional profile & reasoning integration (`full-access`).
- **Custom ACP agents (`acp` instance, flavor `generic`):** any Agent Client Protocol v1 agent you launch with your own command (`full-access`).
- **OpenAI-compatible HTTP endpoints (`openai_http`):** local or remote `/v1` chat-completions servers as seats, streaming answers and thinking; read-only by construction (no tools), plain `http` only for loopback unless explicitly allowed.

Full provider capability matrix, provider instances, retry policy and every slash command family: **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)**.

---

## Key Capabilities

- **Full Slash Command Families:**
  - Goals: `/goal`, `/goal status|pause|resume|budget|clear`
  - Session & History: `/fork`, `/rewind [seq] [chat|files]`, `/clear`, `/compact`, `/btw`
  - Control & Automation: `/steer`, `/schedule list|once|cron|pause|resume|delete`, `/review`, `/discuss`, `/stop`
  - Use `@antigravity /steer <hint>` during a live ACP turn. Once that seat finishes, send a regular `@antigravity` message to start a follow-up. A busy peer does not keep the turn open.
  - Inspection & Config: `/plan`, `/grill-me`, `/boost`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir`, `/worktree`, `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks`
  - Structured Workflows: `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science`
- **Per-Seat Git Worktree Isolation:** Parallel writers work in detached Git worktrees on identical `base_commit`, with SHA-256 verified `preview_patch` → `apply_patch` drift protection and clean-only pruning.
- After **Stop**, use **Resume from checkpoint** for a confirmed Antigravity cancellation. Then send a regular message in the same room. [How to recover and check queued hints](docs/PROVIDERS_AND_SLASH.md#recovering-after-stop).
- **Bidirectional Approvals, Cross-Room Recovery & Verifier Workflows:** Scoped `pending_interactions` (`approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, `handover_confirm`) with policy-hash verification, cross-room `workspace_recovery_interactions` banners for sibling rooms sharing a workspace, symmetric single/parallel workspace fencing, and fail-closed timeouts.
- **Attachments & Durable Scheduler:** Per-message attachments up to `10 MiB` and journaled one-shot/cron scheduling with budget & conflict admission gates.

---

## Performance Gates

| Metric (benchmark baseline of 1.3.0) | Value |
|---|---:|
| Single-file UI bundle (`ui/dist/concile.html`) | **`518.9 KiB`** (budget `520 KiB`) |
| 2-seat parallel turn overhead (mock providers) | **`4.0 ms`** / `25` write transactions |
| 4-seat parallel turn overhead (mock providers) | **`7.8 ms`** / `46` write transactions |
| Autopilot, 2 seats × 2 rounds | **`10.0 ms`** / `52` write transactions |
| Unchanged `concile_app_state` poll | **`278 B`** |
| Idle wakeups | **`0`** |

Measured on an Apple M5 Max with Python 3.9; `tests/test_concile_bench.py` fails on a regression above 10 % (timings via interleaved A/B runs). Gates and module map: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#9-performance-and-architecture-gates); v1.0.0 benchmark history: [docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md).

---

## Tests & Development

```bash
# Python 3.9+ syntax & bytecode verification
/usr/bin/python3 -m compileall -q concile concile_server.py

npm --prefix ui ci
ui/node_modules/.bin/playwright install chromium

# Run complete test suite (CI verifies Python 3.9 via uv, 3.12 & 3.13)
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q

# Rebuild single-file UI bundle after editing ui/src/* (type check + build + budgets)
npm --prefix ui run check

# Release version: one source (concile/__init__.py); updates every copy, --check reports drift
uv run --python 3.9 --no-project python scripts/bump_version.py --check
```

---

## Documentation

| Document | Contents |
|---|---|
| **[docs/GROUP-CHAT.md](docs/GROUP-CHAT.md)** | Group chat, round limits, Autopilot pauses and recovery |
| **[docs/INSTALLATION.md](docs/INSTALLATION.md)** | Prerequisites, installer flags, manual MCP config, Lean MCP tuning, loopback HTTP auth, upgrades & troubleshooting |
| **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)** | Provider drivers and instances (custom ACP agents, OpenAI-compatible HTTP), secret references, retry policy, verified access-mode matrix, complete slash commands, worktrees & workflows |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | Package map, request lifecycle, Autopilot coordinator, stop semantics, persistence & migrations, security model, performance gates |
| **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)** | v1.0.0 release report, Stage 1–3 summary, 3 Gemini 4 Neon counter-audits & live benchmarks |
| **[CHANGELOG.md](CHANGELOG.md)** | Version history and release highlights |
| **[CONTRIBUTING.md](CONTRIBUTING.md)** | Engineering invariants, DAG rules, build & PR checklist |
| **[SECURITY.md](SECURITY.md)** | Threat model, CSP, loopback auth, fail-closed worktrees & vulnerability reporting |

---

## License

Released under the **[MIT License](LICENSE)**.
