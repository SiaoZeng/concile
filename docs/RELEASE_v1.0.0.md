# Concile v1.0.0 — Release, Performance & Modularization Report

**Release:** `v1.0.0` (upgraded from `v0.4.1`)  
**Verification:** `351/351` pytest tests passing, Python 3.9.6 `compileall` clean, 3 independent read-only **Gemini 4 Neon** Gate counter-audits, live stdio-MCP → UDS-Worker → SQLite WAL end-to-end verification, and zero circular imports across all Python & TypeScript modules.

---

## 1. Executive Summary

Concile `v1.0.0` delivers three sequentially audited engineering stages on top of the multi-provider consensus, slash-command, worktree-isolation, and recovery foundation:

1. **Stage 1 — Backend & Frontend Hotspot Elimination (`1e35e0b`, Gate 1 fixes `e3ae7bb`)**
   - Eliminated repeated full-repo `git status -uall` / `inspect_repo` scans on hot paths (`WorktreeManager.has_commits`, 2s TTL lightweight worktree listing, clean-worktree diff fast-path, hoisted batched `git check-ignore --stdin -z` with `--no-renames`).
   - Added single-flight LRU `_state_cache`, async-only streaming flushes with 50 ms coalesced `_notify_change()`, batched quiet `heartbeat_leases()`, shared `PRAGMA data_version` polling cache, and `BoundedSemaphore(64)` connection caps on HTTP & UDS servers.
   - Added 5 composite / dedup SQLite indexes (`idx_request_dedup_run_all`, `idx_workflows_room_updated`, `idx_runs_room_created_id`, `idx_goals_room_updated_id`, `idx_schedules_room_created_id`), reducing all hot `EXPLAIN QUERY PLAN` sorts to **0 `TEMP B-TREE`s**.
   - Slimmed wire payloads via `known_runs_hash` / `runs_hash` elision, compact event metadata (`has_diff: true`), `compact=True` catalog payloads, parallel `warm_catalog_async()`, and per-pattern redaction pre-guards.
   - Added bounded LRU+TTL warm-process pools (`max=16, ttl=600s`) with atomic `in_use` refcounting in `PiAdapter` & `AgyAdapter`, cached `PiRpcClient.get_available_models`, tail-first 64 KiB `transcript.jsonl` scanning, and vectorized WebSocket masking in `codex_daemon.py`.
   - Hardened UI rendering with a 4 MiB byte-capped `renderHtmlCache`, `O(delta)` `StreamingMarkdownView` cursor, `content-visibility: auto`, lazy committed thinking blocks, separate scroll rAF slots with touch/keyboard disengage, and click-safe deferred focus guards.

2. **Stage 2 — UI Bundle & SEP-1865 Transport Diet (`b19d1c9`, Gate 2: PASS)**
   - Replaced `@modelcontextprotocol/ext-apps` + `@modelcontextprotocol/sdk` + `zod` (**97 npm packages removed**, 0 vulnerabilities) with a zero-dependency SEP-1865 JSON-RPC 2.0 `postMessage` bridge ([mcp_app_bridge.ts](../ui/src/mcp_app_bridge.ts)) maintaining 1:1 protocol parity (`2026-01-26`).
   - Added a MathML-only KaTeX esbuild plugin in [build.mjs](../ui/build.mjs) (virtual MathML entry, pure-HTML module stubs, and range-encoded glyph-presence `fontMetricsData.js` preserving exact `\LaTeX` macro metrics) with **0 byte mismatches** across all 47 `_mathmlGroupBuilders` and all 33 environments, 100% compliant with CSP `default-src 'none'`.

3. **Stage 3 — Acyclic Monolith Decomposition (`6c7be55`, `59ac704`, `576b3e7`, Gate 3 fixes `7f88d60`, `96dfd49`)**
   - **Frontend (`ui/src/`):** Decomposed `ui/src/main.ts` (`4,640 → 207 LOC`) into **19 strictly acyclic TypeScript modules** (`types`, `state`, `utils`, `transport`, `sidebar`, `header`, `provider_panel`, `banners`, `slash_popup`, `composer`, `transcript`, `live_zone`, `actions`, `shell`, `main` + `i18n`, `markdown`, `scroll`, `mcp_app_bridge`).
   - **Backend (`concile/` & `concile_server.py`):** Extracted shared [git_utils.py](../concile/git_utils.py) and decomposed `orchestrator.py` (`5,318 → 257 LOC`), `event_log.py` (`2,452 → 340 LOC`), `execution_ledger.py` (`1,715 → 41 LOC`), `scheduler.py` (`1,432 → 861 LOC`), and `concile_server.py` (`1,849 → 840 LOC`) into **42 strictly acyclic Python 3.9+ stdlib modules** with 100% backward-compatible facades and zero circular imports.

---

## 2. Independent Gemini 4 Neon Counter-Audit Gates

Every stage was gated by an independent, strictly read-only **Gemini 4 Neon** audit checking for protocol drift, security/integrity breaks, subtle behavioral changes, and dead code:

| Gate | Scope | Initial Verdict | Key Findings & Resolution |
|---|---|---|---|
| **Gate 1** | Stage 1 (`1e35e0b`) | `BLOCK` → **Resolved (`e3ae7bb`)** | Caught 6 genuine blockers: blur-deferral click swallow, symlinked subdir inside untracked worktree + fail-open ignore filter, `_capture_git_anchor` missing `truncated=True`, warm-pool eviction races on active turns, single-flight stale token overwrite, missing worktree cache invalidation on reuse/stale prune. All 6 fixed + regression-tested. |
| **Gate 2** | Stage 2 (`b19d1c9`) | **PASS** (0 blockers) | Verified 1:1 SEP-1865 wire parity, zero listener leaks on connect timeout, 47/47 KaTeX MathML builders + 33 environments with throwing stub traps (`0` mismatches, `0` traps hit), CSP `default-src 'none'`. Optional sync-send & `katex` exact pin applied in Stage 3. |
| **Gate 3** | Stage 3 (`6c7be55`..`576b3e7`) | `BLOCK` → **Resolved (`7f88d60`, `96dfd49`)** | Backend split passed 100% (270 functions/methods verified, Python 3.9 isolated imports clean). UI split caught 1 missed spread (`...currentRoom` → `...S.currentRoom` in `ui/src/actions.ts:70`) + 5 unused hook registrations, 4 unused UI exports, `Sequence` typing import, and last lazy cycle in `worker.py`. All fixed + Node runtime regression test added. |

---

## 3. Measured Before / After Benchmarks (Live Worker on SQLite WAL)

| Metric | Baseline (Pre-Stage 1) | Concile v1.0.0 (Live) | Delta |
|---|---:|---:|---:|
| **UI Single-File Bundle (`ui/dist/concile.html`)** | `759.1 KiB` (R0) / `617.9 KiB` (S1) | **`386.7 KiB`** | **-49.1%** (vs R0) / **-37.4%** (vs S1) |
| **UI npm Dependencies** | `103` packages | **`6` packages** (`katex`, `marked`, `esbuild`) | **-97 packages** (`0` vulnerabilities) |
| **V8 Eager JS Compile** (Stage 2 vs Stage 1) | `3.96 ms` (`8.59 ms` cachedData) | **`1.77 ms`** (`4.84 ms`) | **-55.3%** / **-43.7%** |
| **`concile_app_state` Incremental Poll** | `25.4 KiB` | **`3.7 KiB`** in **`1.25 ms`** | **-85.4% payload** |
| **`concile_app_state` Unchanged Fast-Path** | Full snapshot | **`302 B`** in **`0.93 ms`** | **-99.9%** |
| **`concile_app_catalog` Warm (`compact=True`)** | `230.2 KiB` (full) | **`149.4 KiB`** in **`11.34 ms`** (`173` cmds) | **-35.1% payload** |
| **SQLite Hot-Query Temp B-Trees** | Temp B-Trees on 4 tables | **`0` `TEMP B-TREE`s** (5/5 indexes active) | **100% index-covered** |
| **Core Facade File Sizes** | `main.ts` 4,640 / `orchestrator.py` 5,318 / `event_log.py` 2,452 LOC | **`207` / `257` / `340` LOC** | Strictly acyclic DAGs |

---

## 4. End-to-End Verification Checklist

- [x] Full regression suite: **`351 passed`** (`pytest tests/ -q`), including Stage 1/2/3 perf, SEP-1865 parity, KaTeX MathML parity, DAG acyclicity, and `optimisticRoomPatch` runtime tests.
- [x] Python 3.9.6 bytecode compilation: `/usr/bin/python3 -m compileall -q concile concile_server.py` clean (`0` errors).
- [x] Real `stdio` MCP proxy → UDS worker → SQLite WAL round-trip verified (`initialize`, `ping`, `tools/list`, `resources/read`, `concile_app_state`, `concile_app_catalog`).
- [x] Static hygiene audit: `0` circular imports, `0` orphan Python/TypeScript modules, `0` unused Python imports, `0` unused UI exports, `0` SQLite data files, `0` personal paths.
- [x] All plugin manifests & server/UI version strings unified to **`1.0.0`**.
