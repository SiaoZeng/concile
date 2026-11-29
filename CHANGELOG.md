# Changelog

All notable changes to **Concile** are documented in this file.  
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/).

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
