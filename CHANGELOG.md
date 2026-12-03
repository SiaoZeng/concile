# Changelog

All notable changes to **Concile** are documented in this file.  
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/).

## [Unreleased]

Toyota-style RCA remediation for Antigravity access policies, Turbo-first room defaults, durable `/goal` workspace lease fencing, and actionable cross-room recovery UX.

### Added
- **Auto-Synced Model `@handles` & Inline Rename (`ui/src/provider_panel.ts`, `ui/src/utils.ts`, `ui/src/composer.ts`, `ui/src/transcript.ts`, `ui/src/live_zone.ts`):** `PROVIDER` stays cleanly bound to the CLI harness while `@handle` automatically tracks the selected model (`@neon`, `@carbon`, `@gpt-6.2-astra`, `@claude-opus-5-5`, `@qwen3.8-flash-next`, collision-safe `-2`/`-3`), with click-to-rename inline editing (empty resets to auto-sync; rejects reserved handles like `default`/`all`/`user`), active run/goal/workflow/approval/worktree lock protection (`🔒`), explicit CLI badges on Mention Chips, Transcript & Live Zone headers, and `⚠` warning preview for unmatched/ambiguous `@mentions`.
- **Compact Hermes Provider & Live Model-Card Discovery (`concile/hermes_adapter.py`, `concile/orchestrator_turns.py`, `concile/db_schema.py`):** Auto-discovers Hermes `profiles/*`, custom `providers:` from `config.yaml` / `profiles/*/config.yaml` (supporting colon model IDs, PyYAML lists, dict lists, and safe local MLX model paths with path-stripped display labels and zero secret exposure), and `~/.hermes/provider_models_cache.json` (`copilot`, `ollama-cloud`, `openai-codex`, …) in a single compact `<optgroup>` model dropdown (`MODEL · <provider>` caption + tooltip) and passes `--provider <name>` + `--model=<id>` / `-p <profile>` to `hermes chat`.
- **Automatic Live Model-Card Sync Across All CLIs (`concile/acp_adapter.py`, `concile/claude_adapter.py`, `concile/orchestrator_catalog.py`, `concile/catalog_service.py`, `concile_server.py`, `ui/src/actions.ts`, `ui/src/header.ts`):** Added `opencode models` discovery (with single-flight lock + 20s negative cache), ACP runtime `availableModels` / `configOptions` discovery + Turn-2 cached `configOptions` reuse, Claude Code `~/.claude/settings.json` / `ANTHROPIC_MODEL` discovery, `mtime`-reactive `catalog_revision` in snapshots (zero double-fetch, zero long-poll busy-loop), silent refresh on Provider Panel open, and compact provider-level `defaultEfforts` hoisting in `compact_catalog_payload()`.
- **Catalog & Model-Handle Regression Suite (`tests/test_concile_catalog_and_handles.py`):** Covers Hermes YAML edge cases, `mtime` auto-refresh, `--provider` / local path invocation, Claude settings discovery, OpenCode negative caching, ACP Turn-2 `configOptions` persistence, live `catalog_revision` stability, pure rename thread preservation vs. provider-change session reset, and Node.js UI handle derivation/validation (`371` passing tests total).
- **Verified Antigravity `read-only` Mode (`concile/agy_adapter.py`):** Unlocked empirically verified `read-only` enforcement on `agy --print` via `--sandbox --settings` deny rules (`write_file(*)`, `command(*)`, `mcp(*)`, `execute_url(*)`, `download_url(*)`) while keeping `workspace-edit` honestly blocked without a stdio approval bridge.
- **Cross-Room Workspace Recovery Banner (`concile/orchestrator_catalog.py`, `concile/ledger_interactions.py`, `ui/src/banners.ts`, `ui/src/actions.ts`):** `get_snapshot()` now exposes `workspace_recovery_interactions` for pending `reconcile_confirm` interactions in sibling rooms sharing the same canonical workspace root (respecting isolated worktree bindings), allowing 1-click Resume/Discard without switching away from the active room.
- **1-Click Policy Unlock Button (`ui/src/provider_panel.ts`, `ui/src/i18n.ts`):** Blocked seat policy warnings now include a localized 1-click button (`Switch to …` / `Auf … wechseln` / `切換至 …`) whenever a mode change can unblock the seat (hidden for worktree/`plan_mode`-induced locks).
- **RCA Regression Suite (`tests/test_concile_rca_lease_and_policy.py`):** Covers terminal `usage_limited` lease release, symmetric single/parallel workspace fencing (pre- and post-expiry), cross-room recovery resolution, `is_usage_limit_error` false-positive hardening, paused-goal survival across workspace contention, and `read-only` verifier priority (`363` passing tests, 0 warnings).

### Changed
- **Turbo / Full-Access Default for New Rooms (`concile/db_schema.py`, `concile/event_log_rooms.py`, `concile/server_dispatch.py`):** Brand-new rooms created via `create_room` or `open_room`/`concile_open` now default to `full-access` (`antigravity: turbo`, `codex`/`claude`/`hermes`: `full-access`) with zero blocked seats; existing rooms preserve their saved modes untouched.
- **Auto-Heal on Provider Switch & Seat Add (`ui/src/provider_panel.ts`):** Switching a seat's provider or adding a seat automatically translates `turbo` ↔ `full-access` and heals blocked access modes (including static fallback before catalog hydration).
- **UTF-8 Minified & i18n-Deduplicated UI Bundle (`ui/build.mjs`):** Enabled `charset: 'utf8'` for esbuild JS/CSS minification, added `createCompactI18nPlugin()` to deduplicate repeated EN/zh-TW/DE key strings at build time, and removed dead CSS/i18n exports, keeping `ui/dist/concile.html` at **`393.3 KiB`** (`402,723` bytes, `~6.7 KiB` under the `400 KiB` cap).
- **Session Migration vs. Stale-Session Reset on Seat Updates (`concile/event_log_rooms.py`):** Pure handle renames (unchanged provider/profile/Hermes-provider) migrate `seat_sessions` in place to preserve live threads, while switching provider/profile/Hermes-provider or removing a seat resets stale `external_thread_id`, `parent_thread_id`, and `last_usage_json` cleanly (preserving `worktree_path`).
- **GitHub Actions CI Matrix & Node-24 Actions (`.github/workflows/ci.yml`):** Preserved Python `3.9` compatibility verification on `ubuntu-latest` (Ubuntu 26.04) via `astral-sh/setup-uv@v10.4.1` (`enable-cache: false`), expanded native `setup-python` matrix to `["3.12", "3.13"]`, enabled `-W error::pytest.PytestUnhandledThreadExceptionWarning`, and upgraded all workflow actions (`checkout@v7`, `setup-python@v7`, `setup-node@v7`) to Node 24.
- **Synced Multilingual Documentation (`README.md`, `README.de.md`, `README.zh-TW.md`, `docs/`, `CONTRIBUTING.md`):** Updated verified Antigravity `read-only` & `Turbo / Full-Access` room defaults, auto-synced model `@handles` & live CLI model-card discovery, CI test commands (`371` tests, Python `3.9` via `uv` + `3.12`/`3.13`), module counts (`42` Python + `19` UI modules), and UI bundle size (`393.3 KiB`).

### Fixed
- **Usage-Limit Workspace Lease Deadlock (`concile/orchestrator_turns.py`, `concile/autopilot.py`):** Deterministic provider usage/rate-limit errors (`TurnExecutionError` with `outcome_unknown=False`) on durable `/goal` runs now transition cleanly to `usage_limited` and release `workspace:`, `seat:`, and `session:` leases instead of stranding peers in `needs_reconcile`; tightened `_USAGE_LIMIT_RE` to eliminate false positives on line/port numbers (`1429`, `:5429`, `_429`) and `recursion limit`.
- **Symmetric Workspace Fencing & Enriched Recovery Errors (`concile/ledger_leases.py`, `concile/orchestrator_turns.py`):** Both single-seat writers and `parallel_shared_writers` now reject recovery-held (`outcome_unknown`) and expired non-reclaimable workspace leases identically from second 0 with actionable room title/ID, `@seat`, and `goal_id` context.
- **Paused-Goal Preservation on Workspace Lock Contention (`concile/orchestrator_turns.py`):** `_finish_unstarted(False)` now runs on `acquire_workspace_lease` conflicts so resuming a `paused` goal against a busy workspace keeps it `paused` instead of marking it terminal `failed`.
- **Multi-Seat Workflow Verifier Selection (`concile/orchestrator_turns.py`):** Prevents writer rooms (`@antigravity` in `turbo` + `@codex`) from hijacking `@antigravity` as a read-only verifier, prioritizes schema-enforced `@claude` when multiple seats are `read-only`, and ensures at least one unblocked worker remains.
- **Pre-Spawn AGY Guard & Stale-Room Refresh (`concile/agy_adapter.py`, `ui/src/banners.ts`):** Direct blocked `AgyAdapter.run_turn()` calls raise `PermissionError` before spawning `agy models` and close warm stdio pipes on teardown; cross-room recovery refresh tracks `S.desiredRoomId` instead of snapping back to a previous room.

## [1.1.0] — 2026-12-03

Concile Autopilot, Native Auto-Compact, and Open-Source Release Hygiene across all 4 desktop hosts (`Antigravity`, `Codex`, `Claude Desktop`, `Hermes`).

### Added
- **Concile Autopilot (`concile/autopilot.py`, `concile/orchestrator_turns.py`):** Autonomous multi-round continuation modes (`off`, `consensus`, `complete`, configurable `1–50` max rounds, default `12`) with Jidoka-Andon safety stops, cross-seat Quorum termination, workspace-delta stagnation detection, peer-handoff / blocker-discussion routing, and `[CONCILE_STATUS ...]` parsing across EN / DE / zh-TW UI controls.
- **Native Auto-Compact (`concile/autopilot.py`, `concile/event_log_rooms.py`):** Threshold-based automatic native context compaction for providers with verified native compaction (`codex`, `antigravity`), including window-percentage (`75%` standard / `90%` emergency), token/cache-delta triggers, cooldown guards, and post-compact baseline tracking.
- **Autopilot & Auto-Compact Regression Suite (`tests/test_concile_autopilot.py`):** Added comprehensive regression tests covering consensus/complete loops, safety stops, stagnation detection, and auto-compact triggers (`359` passing tests total).
- **Open-Source Release Hygiene:** Added MIT [`LICENSE`](LICENSE), GitHub Actions CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml) running Python `3.9` & `3.12` `compileall`/`pytest` and `ui` build verification), and live GitHub repository links across EN / DE / zh-TW READMEs and `docs/INSTALLATION.md`.

### Changed
- **Version Bump to `1.1.0`:** Unified version across `concile/__init__.py`, `concile/http_transport.py`, `concile/codex_adapter.py`, `concile/acp_adapter.py`, `ui/package.json`, `ui/src/main.ts`, `ui/src/state.ts`, `ui/dist/concile.html`, and all host plugin manifests (`antigravity`, `codex`, `hermes`).
- **Sanitized Public Documentation:** Removed machine-local artifact links from historical review docs in `docs/` and updated README badges (`359 passing`, `398.5 KiB` UI bundle).

## [1.0.1] — 2026-11-29

Speedup & Concile Lean release across all 4 desktop hosts (`Antigravity`, `Codex`, `Claude Desktop`, `Hermes`) and all 6 first-class provider harnesses (`AGY`, `Codex`, `Claude`, `ACP`, `Pi`, `Hermes`).

### Added
- **Parallel Multi-Seat Default & Room Runtime Controls:** `chat` and `/discuss` now run enabled seats in parallel by default (`rooms.serial_writers = 0`, toggleable to `Serial` per room; multi-seat durable `/goal` runs remain safely serialized). Default effort for fresh seats lowered to `medium`.
- **AGY Turn-1 Warm Streaming (`concile/agy_adapter.py`):** Persistent `stream-json` warm sessions now start from Turn 1 with live thinking/status streaming and clean respawn on `/clear` or rewind.
- **Single-Layer Anti-Recursion & Lean/Full MCP Diet:** All 6 provider adapters inject `CONCILE_CHILD_SEAT=1` so child seats never spawn recursive Concile servers (intercepted with a zero-tool passive MCP stub). Rooms default to `mcp_profile = 'lean'` (disabling unnecessary external harness MCPs, customizable via `CONCILE_CODEX_MCP_ALLOWLIST` or per-room `Full MCPs` toggle).
- **Composer Effort & Context UX:** Added 1-click room-wide Effort selector, per-seat Context Usage badges with 1-click `/compact`, and shortened active UI poll interval (`400 ms → 200 ms`) across EN / DE / zh-TW.
- **Regression Suites (`tests/test_concile_phase_a.py`, `tests/test_concile_phase_b.py`):** Full coverage of parallel dispatch, anti-recursion stub, Codex/AGY MCP overrides, `PRAGMA data_version` cache coherence, nested `git init` / linked worktree cache invalidation, heartbeat shutdown safety, and lost `writer_fence` abort checks (`343` passing tests, 0 warnings).

### Changed
- **Hot-Path Lean Refactoring:** Replaced per-turn heartbeat threads with a single shared worker lease heartbeat, batched `release_leases()`, eliminated per-chunk streaming fence checks, folded `last_usage` updates into `acknowledge_delivered_events()`, and added `PRAGMA data_version`-coherent `_meta_cache` and `_dedup_cache` (2-seat parallel mock steady-state overhead reduced to `1.73 ms` / `17` write transactions).

### Removed
- **Unused Experimental Codex Daemon Socket Layer:** Removed `concile/codex_daemon.py` and its unused RFC-6455 socket reattach scaffolding (`-738 LOC` net in production/obsolete tests) while keeping durable `/goal` (`start`, `status`, `pause`, `resume`, `clear`, crash reconciliation) and all 6 first-class providers 100% intact.

## [1.0.0] — 2026-11-29

First stable v1.0.0 release across **Google Antigravity**, **ChatGPT / Codex Desktop**, **Claude Desktop**, and **Hermes Desktop / CLI**.  
Full engineering, benchmark, and audit report: [docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md).

### Added
- **Zero-dependency SEP-1865 MCP Apps Bridge (`ui/src/mcp_app_bridge.ts`):** Native JSON-RPC 2.0 `postMessage` client matching protocol `2026-01-26` (handshake, `ping`, `tools/call` with progress timeout reset, `ui/open-link`, `autoResize`, `notifications/cancelled`, teardown).
- **MathML-only KaTeX Build Plugin (`ui/build.mjs`):** Compiles KaTeX from source with HTML-only module stubs and a range-encoded glyph-presence table (`0` byte mismatches across all 47 MathML builders and 33 environments; 100% CSP `default-src 'none'` compliant).
- **SQLite Composite & Dedup Indexes (`concile/db_schema.py`, `concile/workflows.py`):** `idx_request_dedup_run_all`, `idx_workflows_room_updated`, `idx_runs_room_created_id`, `idx_goals_room_updated_id`, `idx_schedules_room_created_id` — eliminating all `TEMP B-TREE` sorts on hot queries.
- **Multilingual Repository Documentation:** Complete READMEs in English ([README.md](README.md)), German ([README.de.md](README.de.md)), and Traditional Chinese / Taiwan ([README.zh-TW.md](README.zh-TW.md)), plus dedicated guides in [docs/INSTALLATION.md](docs/INSTALLATION.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md), [CONTRIBUTING.md](CONTRIBUTING.md), and [SECURITY.md](SECURITY.md).
- **Multi-Seat Consensus & Progress-Aware Timeouts:** Multi-seat routing for slash commands, extended configurable progress-aware Codex turn timeouts, monotonic terminal-status guards, and comprehensive regression tests (`351` tests).

### Changed
- **Version Bump to `1.0.0`:** Unified version across `concile/__init__.py`, `concile/http_transport.py`, `concile/codex_adapter.py`, `concile/acp_adapter.py`, `ui/package.json`, `ui/src/state.ts`, and all 4 host plugin manifests (`antigravity`, `codex`, `claude-desktop`, `hermes`).
- **Acyclic Modular Architecture (Frontend & Backend):**
  - Split `ui/src/main.ts` (`4,640 → 207 LOC`) into 19 acyclic TypeScript modules.
  - Extracted shared `concile/git_utils.py` and split `orchestrator.py` (`5,318 → 257 LOC`), `event_log.py` (`2,452 → 340 LOC`), `execution_ledger.py` (`1,715 → 41 LOC`), `scheduler.py` (`1,432 → 861 LOC`), and `concile_server.py` (`1,849 → 840 LOC`) into 42 acyclic Python 3.9+ stdlib modules with 100% backward-compatible facades.
- **Performance & Wire Efficiency:**
  - Single-file UI bundle reduced from `759.1 KiB` (pre-optimization) / `617.9 KiB` (Stage 1) to **`386.7 KiB`** (`-49.1%`), removing 97 npm packages.
  - Incremental `concile_app_state` polls reduced from `25.4 KiB` to **`3.7 KiB`** (`1.25 ms`); unchanged polls return **`302 B`** (`0.93 ms`).
  - Compact `concile_app_catalog` reduced from `230.2 KiB` to **`149.4 KiB`** (`11.34 ms`, 173 slash commands).
  - Bounded LRU+TTL warm process pools (`max=16`, `ttl=600s`) with atomic `in_use` refcounting for `PiAdapter` and `AgyAdapter`.
- **Portable Plugin Templates & Installer:** Removed all machine-specific home paths from checked-in plugin templates and `scripts/install.sh`.

### Fixed
- Resolved all Gate 1 and Gate 3 Gemini 4 Neon counter-audit blockers (click-safe deferred panel refresh on blur, worktree symlinked-subdirectory rejection & fail-closed ignore filter, `_capture_git_anchor` `truncated=True` propagation, warm-pool eviction refcounting, single-flight cache token freshness, `optimisticRoomPatch` `S.currentRoom` spread, and removal of unused hooks/exports and lazy worker import cycle).
