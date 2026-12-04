<div align="center">

# Concile v1.1.0

**Standalone Multi-Provider AI Group Chat & Consensus Workspace**  
for **Google Antigravity**, **ChatGPT / Codex Desktop**, **Claude Desktop**, and **Hermes Desktop / CLI**

[![Version](https://img.shields.io/badge/version-1.1.0-1A73E8)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.9%2B%20stdlib%20only-3776AB)](#)
[![Protocol](https://img.shields.io/badge/MCP%20Apps-SEP--1865-00A86B)](#)
[![UI Bundle](https://img.shields.io/badge/UI%20bundle-399.4%20KiB%20CSP--safe-orange)](docs/RELEASE_v1.0.0.md)
[![Tests](https://img.shields.io/badge/tests-391%20passing-brightgreen)](#tests--development)

<p>
  <strong>🌐 English</strong> ·
  <a href="README.de.md">Deutsch</a> ·
  <a href="README.zh-TW.md">繁體中文（台灣）</a>
</p>

</div>

---

## Overview

**Concile** lets you run **Antigravity**, **ChatGPT / Codex**, **Claude Code**, **Pi Coding Agent**, **OpenCode (ACP)**, **Antigravity/Hermes ACP**, and **Hermes Agent** side by side inside a single synchronized group-chat room on your local workspace.

- **True Parallel Multi-Seat Consensus:** Send a prompt or slash command once — enabled seats run **in parallel by default** (optional per-room `Serial` toggle for strict single-writer ordering), share room history, support `@seat` targeting, and run structured `/discuss` peer-review rounds with dissent detection.
- **Single-Layer Anti-Recursion & Lean MCP Diet:** `concile` MCP lives strictly on the host layer (`CONCILE_CHILD_SEAT=1` prevents child seats from spawning recursive Concile servers), and rooms default to `Lean MCPs` (toggleable to `Full MCPs` per room) with quick room-wide Effort & `/compact` controls.
- **Shared Cross-Host State:** All desktop hosts share one local SQLite WAL database (`~/.concile/concile.db`, created empty on first launch) through a user-private single-owner worker (`~/.concile/run/worker.sock`, `0700`/`0600`).
- **Zero External Python Runtime Dependencies:** Runs cleanly on pure **Python 3.9+ stdlib** and ships a pre-built, single-file, zero-network UI (`ui/dist/concile.html`, `399.4 KiB`, strict CSP `default-src 'none'`).
- **Concile Autopilot & Native Auto-Compact:** Optional autonomous consensus/completion loops (`concile/autopilot.py`) and native context auto-compaction for long multi-seat sessions.
- **Built-in Live Multilingual UI (`EN` / `DE` / `zh-TW`):** Instant language switching in the header (`🌐 EN` / `🌐 DE` / `🌐 繁中`), via `?lang=en|de|zh-TW`, Hermes `/concile lang <locale>`, or `CONCILE_LANG`.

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
```

See [docs/INSTALLATION.md](docs/INSTALLATION.md#5-runtime-tuning-lean-mcp-diet--parallel-mode) for `CONCILE_CODEX_MCP_ALLOWLIST`, `Lean / Full MCPs`, and per-room `Parallel / Serial` runtime tuning.

---

## Supported Providers & Access Control

Concile enforces **fail-closed access policies**: brand-new rooms start ready-to-run in **`Turbo / Full-Access`** (existing rooms preserve their saved modes), while switching to `read-only` or `workspace-edit` blocks providers without a verified enforcement boundary and offers a **1-click unlock button** plus **provider-switch auto-heal**.

- **Antigravity (`agy` CLI):** Gemini 4 / Claude models, **verified `read-only`** (`--sandbox --settings` deny rules), `turbo` Turn-1 warm `stream-json` pool, `--effort`, native `/goal` start (`workspace-edit` blocked without stdio approval bridge).
- **ChatGPT / Codex (`codex app-server`):** GPT-5.x / 6.x, reasoning effort, native `/goal` lifecycle (clean `usage_limited` lease release on quota limits), `/compact`, `/review`, `/fork`, `/grill-me`, live `/steer`, attachments, Lean/Full MCP override routing (`full-access`).
- **Claude Code (`claude` CLI):** Opus / Sonnet / Haiku, **verified `read-only`** (`--restricted --strict-mcp-config`), **verified bidirectional `workspace-edit`** approval bridge, `full-access`, native `/goal`, `--max-budget-usd`, `--fork-session`.
- **Pi Coding Agent (`pi --mode rpc`):** **Verified `read-only`** (`--tools read,grep,find,ls --no-mcp --no-extensions`), persistent RPC stream, native live `/steer`, warm LRU+TTL pool.
- **OpenCode / Antigravity / Hermes ACP (`* acp`):** ACP v1 capability-gated sessions, dynamic command discovery, single-use `session/request_permission` approvals.
- **Hermes Agent (`hermes` CLI):** Optional profile & reasoning integration (`full-access`).

Full provider capability matrix and every slash command family: **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)**.

---

## Key Capabilities

- **Full Slash Command Families:**
  - Goals: `/goal`, `/goal status|pause|resume|budget|clear`
  - Session & History: `/fork`, `/rewind [seq] [chat|files]`, `/clear`, `/compact`, `/btw`
  - Control & Automation: `/steer`, `/schedule list|once|cron|pause|resume|delete`, `/review`, `/discuss`, `/stop`
  - Inspection & Config: `/plan`, `/grill-me`, `/boost`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir`, `/worktree`, `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks`
  - Structured Workflows: `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science`
- **Per-Seat Git Worktree Isolation:** Parallel writers work in detached Git worktrees on identical `base_commit`, with SHA-256 verified `preview_patch` → `apply_patch` drift protection and clean-only pruning.
- **Bidirectional Approvals, Cross-Room Recovery & Verifier Workflows:** Scoped `pending_interactions` (`approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, `handover_confirm`) with policy-hash verification, cross-room `workspace_recovery_interactions` banners for sibling rooms sharing a workspace, symmetric single/parallel workspace fencing, and fail-closed timeouts.
- **Attachments & Durable Scheduler:** Per-message attachments up to `10 MiB` and journaled one-shot/cron scheduling with budget & conflict admission gates.

---

## v1.0.1 Performance & Modularization Highlights

| Metric | Before | Concile v1.0.1 | Improvement |
|---|---:|---:|---:|
| Single-file UI bundle (`ui/dist/concile.html`) | `759.1 KiB` | **`399.4 KiB`** | **-47.4%** |
| UI npm dependencies | `103` packages | **`6` packages** (`0` vulns) | **-97 packages** |
| 2-seat parallel turn overhead (mock steady-state) | `65.4 ms` / `63` txns | **`1.73 ms`** / **`17` write txns** | **-97.4% overhead** |
| Incremental `concile_app_state` poll | `25.4 KiB` | **`3.7 KiB`** (`1.25 ms`) | **-85.4%** |
| Unchanged `concile_app_state` poll | Full snapshot | **`302 B`** (`0.93 ms`) | **-99.9%** |
| Compact `concile_app_catalog` (warm) | `230.2 KiB` | **`149.4 KiB`** (`11.34 ms`) | **-35.1%** |
| SQLite hot-query `TEMP B-TREE`s | 4 tables | **`0`** (5 composite indexes) | **100% indexed** |
| Module architecture | Monoliths (`4.6k–5.3k LOC`) | **19 UI + 42 Python acyclic modules** | **0 circular imports** |

Full benchmark methodology and independent counter-audit gate results: **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)**.

---

## Tests & Development

```bash
# Python 3.9+ syntax & bytecode verification
/usr/bin/python3 -m compileall -q concile concile_server.py

# Run complete test suite (391 tests — CI verifies Python 3.9 via uv, 3.12 & 3.13)
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q

# Rebuild single-file UI bundle after editing ui/src/*
npm --prefix ui install
npm --prefix ui run build
```

---

## Documentation

| Document | Contents |
|---|---|
| **[docs/INSTALLATION.md](docs/INSTALLATION.md)** | Prerequisites, installer flags, manual MCP config, Lean MCP tuning, loopback HTTP auth, upgrades & troubleshooting |
| **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)** | All 8 provider harnesses, verified access-mode matrix, complete slash commands, worktrees & workflows |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | System topology, UDS v2 worker, SQLite WAL storage, 19-module UI DAG & 42-module Python DAG |
| **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)** | v1.0.0 release report, Stage 1–3 summary, 3 Gemini 4 Neon counter-audits & live benchmarks |
| **[CHANGELOG.md](CHANGELOG.md)** | Version history and release highlights |
| **[CONTRIBUTING.md](CONTRIBUTING.md)** | Engineering invariants, DAG rules, build & PR checklist |
| **[SECURITY.md](SECURITY.md)** | Threat model, CSP, loopback auth, fail-closed worktrees & vulnerability reporting |

---

## License

Released under the **[MIT License](LICENSE)**.
