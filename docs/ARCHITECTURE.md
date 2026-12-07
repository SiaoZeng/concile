# Architecture Overview — Concile v1.1.0

> 🌐 Languages: [English README](../README.md) · [Deutsch](../README.de.md) · [繁體中文（台灣）](../README.zh-TW.md)

Concile is built as a **single-owner local worker** backed by **SQLite WAL**, serving a **single-file SEP-1865 MCP Apps UI** across all desktop hosts with zero external Python runtime dependencies.

---

## 1. High-Level Topology

```mermaid
flowchart LR
    subgraph Hosts["MCP / Web Hosts"]
        AGY["Antigravity Desktop"]
        CDX["ChatGPT / Codex Desktop"]
        CLD["Claude Desktop"]
        HRM["Hermes CLI / Browser"]
    end

    Proxy["concile_server.py<br/>(stdio MCP proxy / CLI)"]
    HTTP["concile/http_transport.py<br/>(Loopback HTTP/1.1 + Auth)"]
    Worker["concile/worker.py<br/>(Single-owner UDS v2 Worker)"]
    Server["ConcileServer + ServerDispatchMixin"]
    Orch["ConcileOrchestrator<br/>(composition root over 12 services)"]
    Store["EventLog + ExecutionLedger +<br/>WorkflowEngine + Scheduler + Worktrees"]
    DB[("~/.concile/concile.db<br/>SQLite WAL + 5 Hot Indexes")]
    Providers["8 Provider Adapters<br/>(agy, codex, claude, pi, acp, opencode, hermes, hermes_acp)"]

    AGY & CDX & CLD --> Proxy
    Proxy -->|"UDS ~/.concile/run/worker.sock"| Worker
    HRM -->|"UDS capability + HTTP cookie/proof"| HTTP
    HTTP --> Server
    Worker --> Server
    Server --> Orch
    Orch --> Store
    Store --> DB
    Orch --> Providers
```

---

## 2. Backend Module DAG (`concile/` — 42 Strictly Acyclic Python Modules)

Every major subsystem is decomposed into focused, circular-import-free modules behind backward-compatible facades (verified automatically by `test_stage3_acyclic_module_dag_and_facade_function_budgets` and `test_control_plane_service_coupling`):

| Subsystem | Facade | Focused Modules |
|---|---|---|
| **MCP Server & HTTP** | [concile_server.py](../concile_server.py) (`897 LOC`) | [http_transport.py](../concile/http_transport.py) (HTML cache + loopback HTTP/1.1), [server_dispatch.py](../concile/server_dispatch.py) (journaled dispatch, typed handler table), [dispatch_models.py](../concile/dispatch_models.py) (request dataclasses, validator, derived input schema), [worker.py](../concile/worker.py) (UDS v2 single-owner process) |
| **Orchestrator** | [orchestrator.py](../concile/orchestrator.py) (composition root, no base classes) | [services/](../concile/services/) (service map in §2.1), [orchestrator_common.py](../concile/orchestrator_common.py), [turns/](../concile/turns/) (`plan.py`, `waves.py`, `coordinator.py`, `seat_turn.py`) |
| **Event Log & SQLite** | [event_log.py](../concile/event_log.py) (`346 LOC`) | [db_schema.py](../concile/db_schema.py) (DDL, migrations, composite indexes), [event_log_rooms.py](../concile/event_log_rooms.py), [event_log_runs.py](../concile/event_log_runs.py) (buffered live streaming & context projection), [search.py](../concile/search.py) + [migrations_007_search.py](../concile/migrations_007_search.py) (full-text search, §4.1), [room_io.py](../concile/room_io.py) (room export/import, §4.1) |
| **Execution Ledger** | [execution_ledger.py](../concile/execution_ledger.py) (`48 LOC`) | [ledger_common.py](../concile/ledger_common.py), [ledger_leases.py](../concile/ledger_leases.py), [ledger_goals.py](../concile/ledger_goals.py), [ledger_interactions.py](../concile/ledger_interactions.py) |
| **Scheduler** | [scheduler.py](../concile/scheduler.py) (`861 LOC`) | [cron_expr.py](../concile/cron_expr.py), [scheduler_admission.py](../concile/scheduler_admission.py) |
| **Workspace & Git** | [worktree_manager.py](../concile/worktree_manager.py), [workspace_evidence.py](../concile/workspace_evidence.py) | [git_utils.py](../concile/git_utils.py) (shared Git subprocess & SHA-256 helpers) |
| **Autopilot, Workflows, Slash, I18N & Security** | — | [autopilot.py](../concile/autopilot.py), [workflow/](../concile/workflow/) (durable workflows: `store` persistence and status transitions, `runner` steps and `drive`, `verifier` independent gate, `handover` confirmed provider handover, `engine` composing `WorkflowEngine`, `kinds` the declarative `WorkflowKind` registry with default steps, verifier policy, handover rules and the preambles the workflow slash commands use as mandate), [slash_commands.py](../concile/slash_commands.py) (parser, catalog, validator), [slash/](../concile/slash/) (command registry: one `SlashCommandSpec` per command with parser, handler and help, grouped by domain), [catalog_service.py](../concile/catalog_service.py), [attachments.py](../concile/attachments.py), [i18n.py](../concile/i18n.py), [redaction.py](../concile/redaction.py), [proc_utils.py](../concile/proc_utils.py) |
| **Provider Adapters** | — | [agy_adapter.py](../concile/agy_adapter.py), [codex_adapter.py](../concile/codex_adapter.py), [codex_recovery.py](../concile/codex_recovery.py), [claude_adapter.py](../concile/claude_adapter.py), [pi_adapter.py](../concile/pi_adapter.py), [providers/acp/adapter.py](../concile/providers/acp/adapter.py), [hermes_adapter.py](../concile/hermes_adapter.py) |


### 2.1 Control-plane services (`concile/services/`)

`ConcileOrchestrator` (`concile/orchestrator.py`) is the composition root and the facade of the control plane. It builds the shared kernel, constructs each service with its collaborators injected as `typing.Protocol` ports (`services/ports.py`), and delegates every public method to the one service that owns it. A service module imports from `concile.services` only `ports` and `runtime`; only the composition root imports service modules (`tests/test_concile_perf.py::test_control_plane_service_coupling`).

| Service (attribute) | Module | Owns | Ports it provides | Ports it uses |
|---|---|---|---|---|
| `InstanceService` (`instances`) | `instances.py` | provider instances, default and instance adapters, model listings, the approval bridge flag | `Instances`, `InstanceCatalog` | `ContinuationSink` (root) |
| `SeatScopeService` (`scopes`) | `scopes.py` | — (seat workspace/worktree, effective access mode, policy hash, isolation) | `SeatScopes` | `Instances` |
| `ScheduleService` (`schedules`) | `schedules.py` | — (scheduler policy, budget and dispatch callbacks) | scheduler callbacks | `Instances`, `TurnDispatcher` |
| `RoomWorkService` (`room_work`) | `rooms.py` | room work counters, room deletion barrier (under `RunRegistry.lock`) | `RoomWork` | — |
| `AutopilotService` (`autopilot`) | `autopilot.py` | the Autopilot session registry (`_sessions`), rolling grace, `transition_hook`; host of `AutopilotCoordinator` | `Autopilot`, `AutopilotSessions` | `SeatScopes`, `RoomWork`, `WaveOpener` (root) |
| `RoomControlService` (`rooms`) | `rooms.py` | the cross-process cancel watcher | `RoomControl` (`RoomStopper`, `Steering`) | `Instances`, `RoomWork`, `AutopilotSessions` |
| `GoalService` (`goals`) | `goals.py` | `reconcile_lock`, `lifecycle_enabled` | `Goals` | `Instances`, `RoomStopper` |
| `InteractionService` (`interactions`) | `interactions.py` | interaction waiters (`_waiters`, `_waiters_lock`), `ttl_seconds` | `Interactions`, `ContinuationSink` (behind the root) | `Instances`, `SeatScopes`, `Goals`, `RoomStopper`, `AutopilotSessions`, `TurnDispatcher` (root) |
| `SlashService` (`slash`) | `slash.py` | — (Concile-native slash commands through the registry `concile/slash/`, `/workflow` resume) | `SlashCommands` | `Instances`, `SeatScopes`, `Steering`, `TurnDispatcher` (root) |
| `CatalogService` (`catalog`) | `catalog.py` | provider catalog caches, skill/agent discovery cache | `SlashCatalog` | `CatalogInstances`, `SeatScopes` |
| `TurnService` (`turns`) | `turns.py` | — (turn engine; host of `WaveRunner` and `SeatTurn`) | `TurnDispatcher`, `WaveOpener` (behind the root) | `Instances`, `SeatScopes`, `RoomWork`, `RoomControl`, `Autopilot`, `Goals`, `Interactions`, `SlashCommands`, `SlashCatalog` |
| `LifecycleService` (`lifecycle`) | `lifecycle.py` | the shutdown sequence (`close()`), dispatch recovery | — | `Goals`, `Interactions`, `AutopilotSessions`, `RoomControl` |

Shared kernel (`services/runtime.py`), each piece with one owner: `ShutdownGate` (`closed`; only `LifecycleService.close` writes it), `RunRegistry` (in-flight runs, active seats, cancel events, cancelled runs; its `lock` also guards the Autopilot registry and the room work counters), `Executors` (`coord` and `seat` pools), `SeatLocks`, `LeaseHeartbeat` (one heartbeat thread, the owner-lease slot), plus the boundary errors (`OrchestratorClosedError`, `InstanceRejected`, `InstanceBusyError`, `RoomDeletionRejected`).

The runtime cycles of the former mixins (turns <-> slash: `/workflow` resume dispatches a turn; turns <-> interactions: a resolved interaction resumes a turn and a seat turn requests an interaction; turns <-> autopilot: the coordinator opens further waves) are closed by the upward ports `TurnDispatcher`, `ContinuationSink` and `WaveOpener`, which the composition root implements by delegating to `TurnService` and `InteractionService`. No service module imports its caller, and the import-time graph of `concile/` is acyclic.

---

## 3. Frontend UI Module DAG (`ui/src/` — 26 Strictly Acyclic TypeScript Modules)

Bundled by [ui/build.mjs](../ui/build.mjs) (UTF-8 minified + build-time i18n key deduplication + MathML-only KaTeX stretchy strip) into a single self-contained HTML artifact (`ui/dist/concile.html`, about `469 KiB`, per-component budgets in `ui/budget.json`, zero external network requests, CSP `default-src 'none'`):

- **Layer 0 (Primitives, zero internal deps):** `types.ts`, `i18n.ts` (`en` / `de` / `zh-TW`), `markdown.ts` (`marked` + MathML-only `katex` + `O(delta)` `StreamingMarkdownView`), `scroll.ts` (Pi-style `follow: "end"` rAF controller), `mcp_app_bridge.ts` (zero-dependency SEP-1865 `postMessage` JSON-RPC 2.0 client), `store.ts` (typed `Store<T>` with selector subscriptions).
- **Layer 1 (Shared State & Pure Utils):** `state.ts` (the `store` of server-derived `AppState` with its read-only view `ST` and selectors, the imperative render state `S`, `D` DOM refs, typed `H` hook registry), `utils.ts` (formatting, badges, slash parsing, blur-safe panel deferral, safe UUID/SHA-256, `openModal`/`confirmDialog`, `announce`, `focusReturner`), `banner.ts` (the one banner component), `diff_view.ts` (unified-diff parser and viewer).
- **Layer 2 (Independent Panels & Actions):** `transport.ts`, `sidebar.ts`, `header.ts`, `provider_panel.ts`, `banners.ts`, `slash_popup.ts`, `composer.ts`, `transcript.ts` (append-only committed DOM), `live_zone.ts` (keyed in-place streaming cards), `actions.ts` (polling, snapshot diffing, dispatch), `shell.ts`, `search.ts`, `room_io_ui.ts`, `notify.ts`, `costs.ts`.
- **Layer 3 (Bootstrap):** `main.ts` wires `registerUiHooks(...)`, binds the store subscriptions (banners, notifications) and the Ctrl/Cmd+K shortcut, registers `app.ontool*` / `app.onhostcontextchanged`, and boots MCP or HTTP transport.

### 3.1 State store, features and accessibility (plan task 5E)

- **Store:** every server-derived slice (current room, room list, runs, goals, seat sessions and policies, interactions, attachments, workflows, worktrees, catalog, status error, HTTP auth) lives in `store` (`state.ts`). Writes go through `store.set(patch)` (one notification pass per write or `store.batch`), reads through `ST`; `applySnapshot` builds one patch per snapshot (`snapshotPatch`, pure). Subscribers select a slice and compare it (`Object.is` or `shallowEqual`): the banners (`selectAlert`, `selectBannerInputs`) and the notifications (`selectNotifyState`) render only when their slice changed; panels that render on every snapshot keep their content keys. `S` keeps imperative render state only (caches, DOM keys, streaming cards, scroll).
- **Search (`search.ts`):** Ctrl/Cmd+K or the sidebar button opens a modal over the `search` action (debounced, room or global scope, `has_more` paging); snippets are split at U+0002/U+0003 into text nodes and `<mark>`. A hit jumps to the message (`[data-seq]`) after switching rooms; only the loaded history (snapshot `event_limit`) can be revealed, otherwise a toast says so.
- **Export/import (`room_io_ui.ts`, server `export_room_chunk`):** app tool results are capped at 1 MiB by some hosts, so export is chunked. The server serializes the whole document deterministically for a given `exported_at`, slices its UTF-8 bytes at `byte_offset` (`chunk_bytes` 64–512 KiB) and returns base64 plus `total_bytes`, the document's SHA-256 and `next_offset`; the client pins the first reply's `exported_at` for later chunks, checks that hash and size never change (a changed room fails as `changed`), that ranges are contiguous, and verifies the SHA-256 of the joined bytes with WebCrypto before saving (fail closed without WebCrypto). Saving uses the host's `ui/download-file` in MCP mode (the sandbox has no `allow-downloads`) and a Blob link in HTTP mode. Import sends the file as one `import_room` request (requests are not capped like results; the server enforces 8 MiB).
- **Notifications (`notify.ts`):** a store subscription diffs running rooms and waiting interactions (approval, user input, handover) and announces turn ends and new waits in-app (toast + live region). Browser notifications are opt-in from the header bell (the permission prompt only follows that click) and are shown only while the page is hidden or unfocused.
- **Cost dashboard (`costs.ts`):** sums replies, tokens and reported cost per seat and per instance from the normalized usage reply events carry (`metadata.usage`, `cost_usd` when `cost_reported`); no server storage, so it covers the loaded snapshot. Reply events do not name their instance; the seat's configured instance is used.
- **Diff viewer (`diff_view.ts`):** per-file `<details>` sections, inline or side-by-side, collapse all; files over 400 lines or 64 KiB start collapsed and are built on first opening, and the Apply gate requires each of them to have been opened.
- **Accessibility:** landmarks (sidebar `navigation`, `main`, transcript `log` with `aria-live=off`, named live-zone `region`), one polite live region for seat status changes, new replies, notes and notices (`announce`), errors as `role=alert` banners and decision cards as named `group`s, the slash popup as a listbox controlled by the composer (`aria-activedescendant`), the room menu as a WAI-ARIA menu (arrows, Home/End, Escape/Tab return to the trigger), arrow keys between conversations, tabs with a roving tabindex, `aria-pressed` segmented controls, native modal dialogs whose focus returns to the opener even after a re-render. `tests/test_concile_ui_a11y.py` drives roles and keyboard paths in headless Chromium.
- **Not done: SSE in HTTP mode.** `concile/http_transport.py` serves long-poll (`concile_app_state` with `wait_ms`, about 150 ms latency); `EventSource` cannot send the `X-Concile-Proof` header, so SSE would need the proof in the URL (logged, cached, leaked via `Referer`) or a second auth scheme. Deferred.

---

## 4. Storage, Concurrency & Performance Design

- **SQLite WAL + Connection Pool:** Dedicated read pool + serialized `BEGIN IMMEDIATE` write transactions (`_write` for visible state mutations, `_write_quiet` for background lease heartbeats that must not wake idle long-pollers).
- **Index-Backed Hot Queries (0 `TEMP B-TREE`s):** Composite tie-breaker indexes cover `workflows`, `schedules`, `runs`, `goals`, and `request_dedup` (`idx_request_dedup_run_all`).
- **Two-Zone Rendering & Incremental Wire Sync:**
  - `concile_app_state` supports `after_seq`, `known_version`, `known_rooms_hash`, `known_runs_hash`, `compact=True`, and single-flight LRU caching (`3.7 KiB` incremental / `302 B` unchanged).
  - Live seat state is owned by the seat coalescer (`concile/turns/coalescer.py`, `EventLog.coalescer`): token deltas buffer in memory with 50 ms coalesced notifications, status transitions are validated against `ALLOWED_TRANSITIONS[seat]` so late deltas never regress a finished/interrupted turn.
  - Seat-run storage (migration 005, `concile/turns/seat_items.py`): `runs.seat_states_json` keeps only each seat's small status part; the streamed items (`partial_text`, `partial_thinking`, `activity`) live in `seat_items` (one row per run, seat and kind, cascade-deleted with the run). The flusher writes only dirty items (at most every 0.25 s per run, ≤ 64 upserts per transaction); transitions and error checkpoints (`partial_event_id`/`checkpoint_seq` on the text item) commit immediately. Readers compose `seat_states` from both (`EventLogRunsMixin._runs_from_rows`), except for a running run this process owns (its live states; `create_run` adopts the new run) and a settled run already composed (`coalescer.settled`, a bounded LRU: every seat-state write requires `status = 'running'`, so a terminal run's seat states never change).
- **Control plane (migration 006, `concile/turns/effects.py`, plan Anhang C):** seat turns (`seat.turn.start`), Autopilot sessions (`room.autopilot`) and room deletions (`room.delete`) are rows in `effects`, claimed per (room, lane) in one `BEGIN IMMEDIATE` transaction and owned by a process lease (`owner:<owner_id>`). A room's `room.delete` barrier refuses every new claim and run of the room across processes; `delete_room` waits for all lane effects, claims the barrier and deletes (cascade). A seat effect is claimed in the seat-lease acquisition transaction and settled in the lease-release transaction (no extra write transaction per seat turn). Start-up recovery cancels a dead owner's process-bound effects, interrupts its runs and frees its leases before dispatch; shutdown settles the owner's open effects deterministically.
- **Turn engine and Autopilot (plan task 4C, `concile/turns/plan.py`, `waves.py`, `coordinator.py`):** `send_message` is a facade: it resolves the message (Stop, pre-dispatch side paths, slash commands, `/goal`), plans the round (`plan_round`), opens one wave (one run: `_open_wave`) and dispatches it from a short `_coord_pool` job. A `WaveRunner` executes the wave as `PARALLEL` (one seat-pool job per seat), `SERIAL` (serial writers in one seat-pool job), `STREAMING` (rolling Autopilot: every seat is booked to the coordinator on its own) or `WORKFLOW`; whoever finishes the last seat settles it, no thread waits for a wave. The first run of an Autopilot session starts an `AutopilotCoordinator`: one event-driven state machine (`COLLECTING` → `GRACE` → `DRAINING` → `DONE`) for the rolling and the synchronous loop (their two intended differences, streaming vs. batch waves and the early `auto_mode=off`/room check, are `LoopPolicy.ROLLING` / `ROUND`; every other step is shared) with one stop/progress evaluation (`evaluate_autopilot_round`). It is stepped by seat completions, wave settlements, Stop/supersession/`close()` (`AutopilotSession.wakeup_cb`) and a shared deadline clock for the grace window, launches every further wave itself (`_launch_autopilot_wave`, never through `send_message`) and owns the `room.autopilot` effect until `DONE`. A session therefore holds no coordinator-pool worker between its waves: any number of concurrent sessions progress through the 16 coordinator workers (T-6). Every seat of a wave, and every workflow step, is one `SeatTurn` (`concile/turns/seat_turn.py`, plan task 4C part c) whose phases share a typed `SeatTurnState`: *prepare* resolves the access policy and the `/btw` variants (read-only sidecar for a busy seat, session fork for an idle one), takes the seat lock or waits in the queue, claims the `seat.turn.start` effect inside the seat-lease transaction, takes the workspace writer fence and builds the prompt projection with exactly the event seqs it carries (I7); *execute* binds the session, auto-compacts native-compaction seats, routes slash commands and streams the provider turn through the seat coalescer (a provider-confirmed lost session is retried once with the full history); *finalize* writes usage and the reply event, acknowledges the delivered events (only the question and the reply when the provider did not receive the prompt), writes a compaction baseline only for a native compaction, checkpoints goals, classifies failures (`ProviderFailure`) and releases the leases in the transaction that settles the effect.
- **Warm Process Pools:** `PiAdapter` and `AgyAdapter` keep bounded LRU+TTL warm pools (`max=16, ttl=600s`) protected by atomic `in_use` refcounting so active turns are never evicted.
- **Per-Seat Worktree Isolation:** Parallel writers operate in detached Git worktrees (`<data_dir>/worktrees/<room_id>/<seat>/`, mode `0700`) on identical `base_commit`, merged back via SHA-256-verified `preview_patch` → `apply_patch` with drift checks.

### 4.1 Full-text search and room export/import (plan task 5A)

- **Index (migration 007, `concile/migrations_007_search.py`):** `events_fts` is a contentless FTS5 table (`content=''`, `contentless_delete=1`, tokenizer `trigram`) over `events.content`, `events.author_seat` and `events.kind`, rowid = `events.seq`. It stores tokens only, never a second copy of the text. Three triggers keep it current: `events_fts_ai` (insert), `events_fts_ad` (delete: rewinds, and room deletion through the `rooms` → `events` cascade) and `events_fts_au` (an update of an indexed column: delete + insert). Every trigger does O(1) index operations per event row, proportional to the event's text; it adds no transaction and no bound statement bytes (benchmark counters unchanged). Measured on Python 3.9 / SQLite 3.50: about 60 µs per KB of event text per insert (1 KB ≈ 0.06 ms, 20 KB ≈ 1.2 ms), and +0.2 ms per 2-seat and +0.4 ms per 4-seat benchmark turn (within the 10 % timing gate). The trigram index takes about 3× the text size on disk. The migration backfills every existing event with `redact_text(content)`; a v1.0.1 database with 489 events migrates 001–007 in 0.24 s (007: 0.15 s).
- **Why trigram:** the word tokenizer `unicode61` cannot split Chinese text and finds no words inside German compounds; trigram matching is case-insensitive substring matching. Terms shorter than three characters cannot use a trigram index; `concile/search.py` matches them with an `instr` scan filter on the joined `events` rows (alone, a full scan of the selected rooms' events).
- **No FTS5:** `fts5_supported()` probes FTS5 with `contentless_delete` (SQLite ≥ 3.43) on an in-memory connection. Without it migration 007 logs a warning and completes without the index, `search` answers `search.unavailable` (journaled `failed`), and the first `search` on a SQLite build with FTS5 creates and backfills the index (`ensure_search_index`, one write transaction, identical DDL, so fresh and late-built schemas are identical).
- **Search (`concile/search.py`, action `search`):** `parse_query` turns the user's text into at most 16 terms (words and `"phrases"`, ≤ 256 characters); `fts_expression` quotes each as an FTS5 string, so operators, column filters and `*`/`^` are literal and no query can raise an FTS5 syntax error. All terms must match (AND). Hits join `events` and `rooms`, exclude rooms with an open room-wide effect (the `room.delete` barrier; a room-restricted search of such a room is refused with `RoomDeletionRejected`), are ordered by `bm25` rank then newest, and are paged with `limit` (≤ 100) / `offset` (≤ 10 000) and `has_more`. Snippets (≤ 200 characters around the first match) are cut from `redact_text(content)` with every match wrapped in U+0002/U+0003. Search and `export_room` stay admitted while the server drains; `import_room` does not.
- **Export/import (`concile/room_io.py`, actions `export_room`, `import_room`):** the document format and its contents are described in the module docstring and in [SECURITY.md](../SECURITY.md) §9. `COLLECTIONS` is the single table-driven spec (document key, column, kind) used by export, validation and import. Export reads one snapshot (`BEGIN` on a read connection, barrier check included). Import validates strictly before writing, maps every id (room, event, run, round, goal, attempt, interaction, workflow) to a fresh one, assigns new event `seq`s explicitly above `sqlite_sequence`, remaps ids inside JSON values (exact string values and dict keys) and `seq`-valued keys order-preservingly, settles live states, and writes the room and all rows in one `BEGIN IMMEDIATE` transaction (the index follows through its trigger).
- **Limits:** `MAX_DOCUMENT_BYTES` = 8 MiB of UTF-8 JSON (export refuses a larger room, import refuses a larger text before parsing; well below the worker's 16 MB RPC line), at most 64 seats and per collection 50 000 events, 20 000 runs, 100 000 seat items, 5 000 goals, 50 000 goal attempts, 20 000 interactions and 2 000 workflows; every text field ≤ 160 000 characters (`MAX_EVENT_CHARS`). Hosts may cap app tool results lower (Antigravity: 1 MiB), so the UI (5E) must handle a refused or truncated in-app export of a large room.
