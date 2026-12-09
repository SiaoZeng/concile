# Architecture — Concile 1.3.0

> 🌐 Languages: [English README](../README.md) · [Deutsch](../README.de.md) · [繁體中文（台灣）](../README.zh-TW.md)

Concile is a **single-owner local worker** backed by **SQLite WAL**, serving a **single-file SEP-1865 MCP Apps UI** to every desktop host, with zero external Python runtime dependencies (Python 3.9+ stdlib). This document describes the code as of 1.3.0; module paths are links into the repository. Security details live in [SECURITY.md](../SECURITY.md), provider and slash-command behavior in [PROVIDERS_AND_SLASH.md](PROVIDERS_AND_SLASH.md), installation, backups and maintenance in [INSTALLATION.md](INSTALLATION.md).

---

## 1. Topology

```mermaid
flowchart LR
    subgraph Hosts["MCP / Web Hosts"]
        AGY["Antigravity Desktop"]
        CDX["ChatGPT / Codex Desktop"]
        CLD["Claude Desktop"]
        HRM["Hermes CLI / Browser"]
    end

    Proxy["concile_server.py<br/>(stdio MCP proxy / CLI)"]
    HTTP["concile/http_transport.py<br/>(loopback HTTP/1.1 + cookie + proof header)"]
    Worker["concile/worker.py<br/>(single-owner UDS worker)"]
    Server["ConcileServer (concile_server.py)<br/>+ ServerDispatchMixin (server_dispatch.py)"]
    Orch["ConcileOrchestrator<br/>(composition root over 12 services)"]
    Turns["concile/turns/<br/>(plan, waves, coordinator, seat turn)"]
    Store["EventLog + ExecutionLedger + EffectStore +<br/>WorkflowEngine + Scheduler + Worktrees"]
    DB[("&lt;data_dir&gt;/concile.db<br/>SQLite WAL, schema v7")]
    Providers["concile/providers/<br/>(7 drivers, 8 default instances,<br/>custom instances)"]

    AGY & CDX & CLD --> Proxy
    Proxy -->|"UDS &lt;data_dir&gt;/run/worker.sock"| Worker
    HRM -->|"UDS capability → HTTP cookie + X-Concile-Proof"| HTTP
    HTTP --> Server
    Worker --> Server
    Server --> Orch
    Orch --> Turns
    Turns --> Store
    Orch --> Store
    Store --> DB
    Turns --> Providers
```

The default `<data_dir>` is `~/.concile` (`CONCILE_DATA_DIR`, `--data-dir`). Exactly one process owns a data directory (the worker, or a standalone/HTTP server); MCP hosts reach it through the stdio proxy over the user-private Unix socket.

---

## 2. Package map (`concile/`)

The Python package has 132 modules (two of them the generated Codex app-server protocol bindings in `concile/providers/codex/_generated/`). Its import-time graph is acyclic and no import cycle (deferred imports included) touches the control plane (`tests/test_concile_perf.py::test_stage3_acyclic_module_dag_and_facade_function_budgets`, `::test_control_plane_service_coupling`).

| Area | Modules | Role |
|---|---|---|
| **Entry points & transport** | [concile_server.py](../concile_server.py), [worker.py](../concile/worker.py), [http_transport.py](../concile/http_transport.py), [mcp_protocol.py](../concile/mcp_protocol.py), [jsonrpc.py](../concile/jsonrpc.py) | MCP stdio server/proxy and CLI (`--worker`, `--http`, `--status`, `--drain`, `--backup`, `--maintenance`), the single-owner UDS worker, the loopback HTTP bridge |
| **Dispatch** | [server_dispatch.py](../concile/server_dispatch.py), [dispatch_models.py](../concile/dispatch_models.py) | `concile_app_dispatch`: payload → frozen request dataclass per action (stdlib validator, field-named refusals, derived input schema) → handler table `DISPATCH_TABLE`; every mutating action is journaled (request id, outcome) |
| **Orchestrator** | [orchestrator.py](../concile/orchestrator.py), [orchestrator_common.py](../concile/orchestrator_common.py), [services/](../concile/services/) | Composition root and facade; control-plane services behind `typing.Protocol` ports (§2.1) |
| **Turn engine** | [turns/plan.py](../concile/turns/plan.py), [turns/waves.py](../concile/turns/waves.py), [turns/coordinator.py](../concile/turns/coordinator.py), [turns/seat_turn.py](../concile/turns/seat_turn.py), [turns/effects.py](../concile/turns/effects.py), [turns/coalescer.py](../concile/turns/coalescer.py), [turns/seat_items.py](../concile/turns/seat_items.py), [autopilot.py](../concile/autopilot.py) | Pure round planning, waves (one run each), the Autopilot coordinator, one seat turn as an object, the persisted control plane (`effects`), live seat state and its storage; `autopilot.py` holds the round evaluation (`evaluate_autopilot_round`) and status parsing |
| **Provider layer** | [providers/](../concile/providers/) and the CLI adapters behind its drivers ([agy_adapter.py](../concile/agy_adapter.py), [agy_profile.py](../concile/agy_profile.py), [claude_adapter.py](../concile/claude_adapter.py), [codex_adapter.py](../concile/codex_adapter.py), [codex_recovery.py](../concile/codex_recovery.py), [hermes_adapter.py](../concile/hermes_adapter.py), [pi_adapter.py](../concile/pi_adapter.py)) | §2.2 |
| **Slash commands** | [slash/](../concile/slash/), [slash_commands.py](../concile/slash_commands.py), [providers/slash_modes.py](../concile/providers/slash_modes.py) | One `SlashCommandSpec` per built-in command, declared in its domain module (`goal`, `session`, `turn`, `schedule`, `worktree`, `settings`, `info`, `workflow`, `native_ui`; `skills` discovers workspace/CLI skills); `slash_commands.py` parses, lists and validates through the registry; `slash_modes.py` maps command × provider to an execution kind |
| **Workflows** | [workflow/](../concile/workflow/) | Durable multi-step workflows: `store` (rows, status transitions, CRUD, export), `runner` (steps, resume, `drive`), `verifier` (independent gate, Spec v2 D4), `handover` (confirmed provider handover), `engine` (`WorkflowEngine`), `kinds` (declarative `WorkflowKind` registry: default steps, verifier policy, handover rules, preamble, `default_objective`, `native_command`, `native_single_step`) |
| **Event log & SQLite** | [event_log.py](../concile/event_log.py), [event_log_rooms.py](../concile/event_log_rooms.py), [event_log_runs.py](../concile/event_log_runs.py), [event_log_write.py](../concile/event_log_write.py), [db_schema.py](../concile/db_schema.py), `migrations_002_…`–`migrations_007_…` | Connection pool and write transactions, rooms, runs and context projection, the single redacting writer of `events`, DDL and the migration runner (§5) |
| **Search, export/import, maintenance** | [search.py](../concile/search.py), [room_io.py](../concile/room_io.py), [db_maintenance.py](../concile/db_maintenance.py) | Full-text search over `events_fts`, room export/import as a versioned JSON document, `--backup` and `--maintenance [--vacuum] [--reredact-events]` |
| **Execution ledger** | [execution_ledger.py](../concile/execution_ledger.py), [ledger_common.py](../concile/ledger_common.py), [ledger_leases.py](../concile/ledger_leases.py), [ledger_goals.py](../concile/ledger_goals.py), [ledger_interactions.py](../concile/ledger_interactions.py) | Status enums and allowed transitions, leases (seat, workspace, session, owner), goals and goal attempts, interactions, request journal |
| **Scheduler** | [scheduler.py](../concile/scheduler.py), [cron_expr.py](../concile/cron_expr.py), [scheduler_admission.py](../concile/scheduler_admission.py) | Cron/once schedules in the user's time zone, atomic claims with owner leases, `schedule_runs` history |
| **Workspace & Git** | [worktree_manager.py](../concile/worktree_manager.py), [workspace_evidence.py](../concile/workspace_evidence.py), [git_utils.py](../concile/git_utils.py) | Per-seat worktrees, workspace anchors and artifact progress, hardened Git subprocesses |
| **Cross-cutting** | [redaction.py](../concile/redaction.py), [proc_utils.py](../concile/proc_utils.py), [i18n.py](../concile/i18n.py) + [i18n_shared.json](../concile/i18n_shared.json), [log.py](../concile/log.py), [attachments.py](../concile/attachments.py), [catalog_service.py](../concile/catalog_service.py) | Secret redaction, child environments and process-tree termination (`UNSAFE_ENV_NAMES`), EN/DE/zh-TW messages (the shared file is the single source of every key the server names for the UI; `ui/build.mjs` bundles it), logging, attachments, catalog helpers |

`concile/__init__.py` holds the only version literal; `scripts/bump_version.py` rewrites every copy (plugin manifests, UI package files, README badges) and `--check` reports drift (`tests/test_version_consistency.py`). The UI build injects the version (`__CONCILE_VERSION__`), shown in the sidebar.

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
| `LifecycleService` (`lifecycle`) | `lifecycle.py` | start-up recovery (plan Anhang C.4), the shutdown sequence (`close()`, C.5), dispatch recovery | — | `Goals`, `Interactions`, `AutopilotSessions`, `RoomControl` |

Shared kernel (`services/runtime.py`), each piece with one owner: `ShutdownGate` (`closed`; only `LifecycleService.close` writes it), `RunRegistry` (in-flight runs, active seats, cancel events, cancelled runs; its `lock` also guards the Autopilot registry and the room work counters), `Executors` (`coord` pool with 16 workers, `seat` pool with 24), `SeatLocks`, `LeaseHeartbeat` (one heartbeat thread, the owner-lease slot), plus the boundary errors (`OrchestratorClosedError`, `InstanceRejected`, `InstanceBusyError`, `RoomDeletionRejected`).

The runtime cycles between services (turns ↔ slash: `/workflow` resume dispatches a turn; turns ↔ interactions: a resolved interaction resumes a turn and a seat turn requests an interaction; turns ↔ Autopilot: the coordinator opens further waves) are closed by the upward ports `TurnDispatcher`, `ContinuationSink` and `WaveOpener`, which the composition root implements by delegating to `TurnService` and `InteractionService`.

### 2.2 Provider layer (`concile/providers/`)

| Module | Role |
|---|---|
| [base.py](../concile/providers/base.py) | The contract: `Capabilities` (typed, one flag per decision the engine makes), `InstanceSpec`, `SeatRef`, the turn events (`TurnStarted`, `TextSnapshot`, `ToolActivity`, `RuntimeRequest`, `UsageReport`, `SessionBound`, `ContextDelivered`, `SteerUpdated`, `TurnTerminal`), `ProviderFailure`, the `SeatSession` and `ProviderDriver` protocols, and `run_turn`, which drives one session turn and retires the seat's warm state when the turn's `TurnTerminal.disposition` is `broken` (`reset_warm_session`) |
| [drivers.py](../concile/providers/drivers.py) | Declarative driver specs (pure data + validation, no adapter imports): capabilities, the config schema per driver (`ConfigField`: kind `text`/`url`/`ref`/`select`/`lines`/`headers`/`bool`/`int`, label/help keys), credential families, the ACP flavors, the 8 `DEFAULT_INSTANCES` |
| [registry.py](../concile/providers/registry.py) | `DRIVERS`: exactly one native driver per kind (`codex`, `claude`, `pi`, `antigravity`, `hermes`, `acp`, `openai_http`); `build_instance`/`bind_instance` never raise (an unusable instance is `Unavailable(code, reason)`); read-only accessors the engine uses instead of provider-name tables (`capabilities_for`, `label_for`, `access_mode_options_for`, …) |
| [instances.py](../concile/providers/instances.py), [env.py](../concile/providers/env.py) | Instance validation and persistence (`provider_instances`, migration 004), reason codes (`REASON_CODES`); the child environment of an instance (env overlay, `env:`/`keychain:` references resolved at bind time, `unsafe_env` names refused) |
| [driver_base.py](../concile/providers/driver_base.py), [oneshot_drivers.py](../concile/providers/oneshot_drivers.py) | Common driver base; the native drivers of the one-process-per-turn CLIs (Claude Code, Hermes, Antigravity) |
| [codex/](../concile/providers/codex/), [pi/](../concile/providers/pi/), [acp/](../concile/providers/acp/), [openai_http/](../concile/providers/openai_http/) | Driver packages: Codex `app-server` (protocol, session, policy, CLI), Pi RPC, generic ACP v1 with flavors `opencode`/`agy`/`hermes`/`generic` (`adapter`, `session`, `wire`, `policy`, `flavors`), the OpenAI-compatible HTTP driver (stdlib `urllib`, SSE streaming, no tools) |
| [transport/](../concile/providers/transport/) | `oneshot.py`: the stream runner of one-shot CLIs (spawn, stderr tail, progress watchdog, Stop, teardown); `rpc_connection.py`: one JSON-RPC-over-stdio connection (Codex, Pi, ACP) |
| [pool.py](../concile/providers/pool.py) | One `SessionPool` for every warm provider process: leased or `busy` sessions are never evicted; idle ones close by LRU per instance, global budget and idle TTL |
| [failure.py](../concile/providers/failure.py), [retry.py](../concile/providers/retry.py), [timeouts.py](../concile/providers/timeouts.py), [usage.py](../concile/providers/usage.py), [compat.py](../concile/providers/compat.py) + `compat.json` | Failure classification at the provider boundary (`usage_limit`, `auth`, `outcome_unknown`, …), the per-instance `RetryPolicy`, turn deadlines, normalized `Usage`, CLI minimum versions (local override `<data_dir>/compat.local.json`) |
| [slash_modes.py](../concile/providers/slash_modes.py) | Execution kind of every built-in command per provider (`native`, `concile`, `prompt_template`, `native_ui_only`), gated `native` modes (`NATIVE_REQUIRES`: `/compact` needs `native_compact`) |

A seat names an `instance` (missing → its provider's default instance). Provider-name literals outside `concile/providers/` are limited by a shrinking allowlist (`tests/test_concile_arch.py`), so new provider decisions go through capabilities. Configuration, reason codes, the retry policy and the pool sizes are documented in [PROVIDERS_AND_SLASH.md](PROVIDERS_AND_SLASH.md) §1.

---

## 3. Request lifecycle

1. **Host → server.** An MCP host calls a tool over stdio; `concile_server.py` proxies it over `<data_dir>/run/worker.sock` to the worker, which runs `ConcileServer`. In HTTP mode `http_transport.py` accepts `POST /api/tool` only with the session cookie, the `X-Concile-Proof` header and exact loopback `Host`/`Origin`.
2. **Dispatch.** `concile_app_dispatch` parses the payload once into its request dataclass (`dispatch_models.py`); a refused payload is journaled `failed` before any write. Every dispatch (except the `request_status` lookup) reserves its request id in the request journal (`_journaled_dispatch`) and records the outcome (`completed`, `failed`, or `outcome_unknown` when it is not known); a message send additionally deduplicates on `client_request_id`, so a retried send returns the recorded outcome instead of running twice. The UI sends the queries `search` and `export_room_chunk` without a retry identity. While the server drains, only `stop_run`, `copy_room`, `search`, `export_room` and `export_room_chunk` are admitted. The handler (`DISPATCH_TABLE`) calls the orchestrator facade.
3. **Send.** `TurnService.send_message(SendRequest)` refuses work after `close()` began and admits the call as room work (refused with `RoomDeletionRejected` while the room's deletion barrier is up). `_send` validates the inputs, then `turns/plan.route_send` decides from gathered facts whether the message is a Stop, a `/discuss`, which seats it targets; side paths return early: queued guidance and the auto-live-steer of a running seat (`_send_side_path`), then attachment and slash validation, Concile-answered slash commands and `/goal` control (`_prepare_turn`), all before a chat event is written or a provider touched. An unresolvable target is journaled as refused.
4. **Wave.** `open_wave` plans the round (`plan_round`: serial or parallel writers, verifier seat, Autopilot start/continue/roll, timeouts via `plan_timeouts`) and opens one run; `_dispatch_wave` hands it to a short coordinator-pool job. `WaveRunner` (`turns/waves.py`) executes it as `PARALLEL` (one seat-pool job per seat), `SERIAL` (serial writers in one job), `STREAMING` (rolling Autopilot: each seat booked to the coordinator on its own) or `WORKFLOW`; whoever finishes the last seat settles the wave. No thread waits for a wave.
5. **Seat turn.** Each seat is one `SeatTurn` (`turns/seat_turn.py`) with a typed `SeatTurnState`: *prepare* resolves the access policy and the `/btw` variants, takes the seat lock or queues, claims the `seat.turn.start` effect inside the seat-lease transaction, takes the workspace writer fence and builds the prompt projection with exactly the event seqs it carries; *execute* binds the session, auto-compacts native-compaction seats, routes slash commands and streams the provider turn (`providers.base.run_turn`) through the seat coalescer, retrying under the instance's retry policy (`SeatTurn._invoke`) and once with the full history after a provider-confirmed lost session; *finalize* writes usage and the reply event, acknowledges the delivered events, writes a compaction baseline only for a native compaction, checkpoints goals, classifies failures (`ProviderFailure`) and releases the leases in the transaction that settles the effect.
6. **Events and polling.** Every `events` row goes through `event_log_write.insert_event` (§6). The UI polls `concile_app_state` (`after_seq`, `known_version`, `known_rooms_hash`, `known_runs_hash`, `compact`, long-poll `wait_ms`); unchanged polls return a few hundred bytes (§7).

---

## 4. Turn engine and Autopilot coordinator

- **Pure planning:** `turns/plan.py` (`route_send`, `plan_round`, `plan_timeouts`) performs no I/O, locking, clock or randomness and stays within a per-function budget (`tests/test_concile_arch.py::test_pure_turn_planning_modules`).
- **Coordinator:** the first run of an Autopilot session starts an `AutopilotCoordinator` (`turns/coordinator.py`): one event-driven state machine per session (`COLLECTING` → `GRACE` → `COLLECTING` … → `DRAINING` → `DONE`) for both the rolling loop (multi-seat parallel sessions, streaming waves) and the synchronous loop (single-seat and serial sessions, batch waves), with one stop/progress evaluation (`evaluate_autopilot_round`). `LoopPolicy.ROLLING` / `ROUND` carry the only behavioral difference, the wave kind (streaming vs. batch, with the rolling grace window of `DEFAULT_ROLLING_GRACE_S` = 3 s). The coordinator is re-entered by seat completions, wave settlements, Stop/supersession/`close()` (`AutopilotSession.wakeup_cb`) and a shared deadline clock; it launches every further wave itself (`AutopilotService.launch_autopilot_wave`, never through `send_message`) and owns the session's `room.autopilot` effect until `DONE`. A session therefore holds no coordinator worker between its waves, so any number of sessions progress through the 16 coordinator workers.
- **Discuss rounds:** in a parallel `/discuss` round (also inside Autopilot) no seat sees a peer's answer to the same round; it gets it with its next round.
- **Usage limits:** a seat whose `ProviderFailure.cls` is `usage_limit` is parked by the Autopilot coordinator (`AutopilotCoordinator._park_usage_limited`): it gets no further wave, wake or handoff and does not count for the quorum, while the other seats go on (note `autopilot_event: seat_parked`). It is woken once its reset time has passed; an unknown or already past reset time keeps it parked for the session. The session stops with `usage_limit` (resumable) only when no seat that is not parked is left, or when the other seats reach the quorum while one is parked; when every limited seat reported a reset time, the stop note names it (`reset_at`). An uncertain outcome is checked first (`needs_reconcile`, leases held), so a `/goal` turn that changed the workspace before hitting a limit is reconciled rather than ended as a quota stop.

---

## 5. Cancellation and stop semantics

- **Stop** (`RoomControlService.stop_room_run`, `/stop [@seat]`, the Stop button) first persists the cancel request (`request_cancel`), then sets the in-process cancel events of the runs and seats it targets and of every run of the same Autopilot session, and wakes their coordinators. A second process sharing the database learns about it through the cancel watcher (`_cancel_watch_loop`, 0.2 s), so a Stop works across hosts. `_retry_cancel` closes the race of a provider that registers its process or turn id just after Stop was pressed (window 15 s); a Stop that lands during ACP model selection is kept and the turn ends before its prompt is written. Orphaned `running` rows without a live owner are reaped.
- **Stop wins over a late result:** a Stop requested before a turn's end was classified ends it as `cancelled`, also when the provider then reports an error such as Antigravity's `interrupted` result. A Stop during a retry wait ends the wait at once and the turn as `cancelled`.
- **Answers that still arrive (decision E-6):** a seat the Stop reached that still delivers its answer stays `completed` and the answer is kept; the Autopilot's `user_stop` note lists the stopped seats apart from those that finished (`stop_report: {stopped, finished}` in the note's metadata and the `send_message` response). There is no extra seat or run status for this.
- **`auto_mode=off` mid-session (decision E-7):** both loop kinds evaluate the running round first, so its terminal note (`need_human`, quorum, `seat_error`, …) still appears; only a round that would continue ends as `auto_off`. A deleted room ends the session at once in both modes.
- **Supersession:** a new session in the same room marks older sessions superseded (`superseded_ev`, never `cancel_ev`): their running turns finish without being interrupted and no "Stopped by user" note is written.
- **Shutdown** (`LifecycleService.close`, idempotent): admission closes, the scheduler stops, pending interactions are denied, local runs and Autopilot sessions are interrupted with a bounded wait, the coordinator and seat pools shut down with `cancel_futures`, then the effect worker stops, the coalescer flushes, the session pool closes its sessions in parallel (5 s each, then the process group of any that hang is killed), the heartbeat stops and the owner's leases are released. Autopilot reports the stop reason `shutdown`.
- **Room deletion:** a persisted `room.delete` barrier (§6) refuses every new seat turn, run and Autopilot session of the room, also from another process; the room is deleted only after every seat turn and the coordinator settled (bounded by 20 s, after which the room stays and accepts work again).

---

## 6. Persistence and migrations

- **SQLite WAL + connection pool:** a read pool plus serialized `BEGIN IMMEDIATE` write transactions (`_write` for visible mutations, `_write_quiet` for background lease heartbeats that must not wake idle long-pollers). Concile requires SQLite ≥ 3.35 (`MIN_SQLITE_VERSION`) and says so at start-up. Composite tie-breaker indexes keep the hot queries free of `TEMP B-TREE` sorts (`tests/test_concile_perf.py::test_stage1_sqlite_query_plans_have_zero_temp_btrees_and_use_dedup_index`).
- **Migrations** (`db_schema.MIGRATIONS`, `PRAGMA user_version` = schema version): each pending migration runs once in its own transaction after an automatic backup to `<data_dir>/backups/concile-<UTC>-v<n>.db` (`0600`, never deleted automatically); a database newer than the running Concile is refused before anything is written (`db.newer_than_app`).

  | # | Migration | Content |
  |---|---|---|
  | 001 | baseline (`db_schema.py`) | Brings databases created by v1.0.0 … v1.2.0 to one schema; replaces the former ad-hoc start-up fixes |
  | 002 | [status CHECK constraints](../concile/migrations_002_status_checks.py) | `CHECK(status IN …)` on runs, seat runs, goals, goal attempts, interactions, workflows, schedules; unknown legacy values mapped to a terminal value and listed in `meta.migration_002_report` |
  | 003 | [schedules](../concile/migrations_003_schedules.py) | Per-schedule time zone (`schedules.tz`), claim columns, counters, `schedule_runs` |
  | 004 | [provider instances](../concile/migrations_004_provider_instances.py) | `provider_instances` and the default instances |
  | 005 | [seat items](../concile/migrations_005_seat_items.py) | `seat_items` (streamed text, thinking, activity per run, seat and kind); `runs.seat_states_json` keeps only the status part |
  | 006 | [effects](../concile/migrations_006_effects.py) | `effects`, the persisted control plane of a room |
  | 007 | [full-text search](../concile/migrations_007_search.py) | `events_fts` (contentless FTS5, trigram) and its triggers; backfill of existing events |

- **Seat items and the coalescer (migration 005):** live seat state is owned by the seat coalescer (`turns/coalescer.py`, `EventLog.coalescer`); status transitions are validated against the allowed transitions, so late deltas never regress a finished turn. Streaming partials are batched per seat item and flushed at most every 0.25 s per run (≤ 64 upserts per transaction, change notifications coalesced to 50 ms); transitions and the error checkpoint of a failed seat commit immediately. Readers compose `seat_states` from both tables, except for a running run this process owns (its live states) and a settled run already composed (a bounded LRU: a terminal run's seat states never change).
- **Effects (migration 006, `turns/effects.py`, plan Anhang C):** seat turns (`seat.turn.start`), Autopilot sessions (`room.autopilot`) and room deletions (`room.delete`) are rows in `effects`, claimed per (room, lane) in one `BEGIN IMMEDIATE` transaction and owned by a process lease (`owner:<owner_id>`). A seat effect is claimed in the seat-lease acquisition transaction and settled in the lease-release transaction (no extra write transaction per seat turn); if that transaction fails, settlement and lease release are retried separately, so a live owner never keeps a `running` seat effect that blocks the deletion barrier. Start-up recovery cancels a dead owner's effects, interrupts its runs (the streamed partial answer is kept), frees its leases and completes an interrupted room deletion before dispatch.
- **One event writer:** every `events` row is written by `event_log_write.insert_event`, which redacts content and metadata on every write (messages, checkpoints, notices, room forks, imports); `event_log_write.reredact_event_rows` is the one allowed `UPDATE` of `events` (used by `--maintenance --reredact-events`). `tests/test_concile_event_write.py` fails on any other `INSERT INTO`/`UPDATE` of `events`.
- **Backup and maintenance (`db_maintenance.py`):** `--backup` writes a verified private copy to `<data_dir>/backups/` even while the worker runs; `--maintenance` (refused while a Concile process owns the data directory) runs `integrity_check`, `foreign_key_check`, `optimize` and a WAL checkpoint; `--vacuum` switches to incremental auto-vacuum; `--reredact-events` backs up first, then rewrites only rows whose redacted content or metadata differs, in one transaction (the search index follows through its update trigger; the JSON report carries counts only). Nothing runs automatically. Restore steps: [INSTALLATION.md](INSTALLATION.md) §8.

### 6.1 Full-text search and room export/import

- **Index (migration 007):** `events_fts` is a contentless FTS5 table (`content=''`, `contentless_delete=1`, tokenizer `trigram`) over `events.content`, `events.author_seat` and `events.kind`, rowid = `events.seq`. It stores tokens only, never a second copy of the text. Three triggers keep it current: `events_fts_ai` (insert), `events_fts_ad` (delete: rewinds, and room deletion through the `rooms` → `events` cascade) and `events_fts_au` (an update of an indexed column). Each trigger does O(1) index operations per event row, proportional to the event's text, and adds no transaction. Measured on Python 3.9 / SQLite 3.50: about 60 µs per KB of event text per insert; the trigram index takes about 3× the text size on disk. The migration backfills every existing event with the redacted text; a v1.0.1 database with 489 events migrates 001–007 in 0.24 s.
- **Why trigram:** the word tokenizer `unicode61` cannot split Chinese text and finds no words inside German compounds; trigram matching is case-insensitive substring matching. Terms shorter than three characters cannot use the index; `search.py` matches them with an `instr` scan filter on the joined `events` rows.
- **No FTS5:** `fts5_supported()` probes FTS5 with `contentless_delete` (SQLite ≥ 3.43). Without it migration 007 completes without the index, `search` answers `search.unavailable`, and the first search on a capable SQLite creates and backfills the index (`ensure_search_index`, identical DDL). A database opened by a runtime without it gets its index triggers dropped on open (`disable_unloadable_search_index`, logged, no data loss: the index is derived), so event writes keep working; the first search on a capable runtime rebuilds the index.
- **Search (`search.py`, action `search`):** `parse_query` turns the text into at most 16 terms (words and `"phrases"`), `fts_expression` quotes each, so FTS5 operators are literal and no query raises a syntax error. All terms must match. Hits exclude rooms under their deletion barrier, are ordered by `bm25` rank then newest, and are paged (`limit` ≤ 100, `offset` ≤ 10 000, `has_more`). Snippets (≤ 200 characters) are cut from re-redacted text with matches wrapped in U+0002/U+0003. `search` and `export_room` stay admitted while the server drains; `import_room` does not.
- **Export/import (`room_io.py`, actions `export_room`, `export_room_chunk`, `import_room`):** `COLLECTIONS` is the single table-driven spec (document key, column, kind) used by export, validation and import. Export reads one snapshot and redacts every string field and JSON value where it builds the document, so `export_room` and the base64 chunks of `export_room_chunk` carry identical, `pre_redacted` bytes; chunks (64–512 KiB) are slices of the deterministic document for a pinned `exported_at`, with `total_bytes`, the document's SHA-256 and `next_offset`. Import validates strictly before writing, maps every id to a fresh one (also inside JSON values), assigns new event `seq`s, settles live states and writes everything in one `BEGIN IMMEDIATE` transaction. The imported room is **quarantined**: no workspace (the document's `workspace_path` is ignored), MCP profile `lean`, every seat and the room default `read-only`, Autopilot `off`, no extra directories, primary writer or worktrees. Exports contain no provider credentials, instances, session bindings, leases, effects, request journal, schedules, attachments or worktrees.
- **Limits:** `MAX_DOCUMENT_BYTES` = 8 MiB of UTF-8 JSON, at most 64 seats and per collection 50 000 events, 20 000 runs, 100 000 seat items, 5 000 goals, 50 000 goal attempts, 20 000 interactions and 2 000 workflows; every text field ≤ 160 000 characters (`MAX_EVENT_CHARS`). Hosts may cap app tool results lower (Antigravity: 1 MiB), which is why the UI exports in chunks.

---

## 7. Security model (summary)

Full threat model and protections: [SECURITY.md](../SECURITY.md).

- **Local-only transport:** the worker socket lives in a `0700` directory as a `0600` socket; the HTTP bridge binds to loopback only and requires a one-time UDS capability exchanged for a port-scoped `HttpOnly; SameSite=Strict` cookie **plus** the `X-Concile-Proof` header and exact loopback `Host`/`Origin`; every HTTP response carries clickjacking protection. The UI is one file under CSP `default-src 'none'`.
- **Redaction with a single writer:** `redaction.py` is table-driven (positive/negative corpus); the only writer of `events` redacts content and metadata on every write, the search index sees only redacted text, snippets and exports are redacted again. Stored rows from before a rule existed are re-redacted only on request (`--maintenance --reredact-events`).
- **Fail-closed access:** restricted modes are offered only where the provider enforces a boundary; an unknown stored access mode resolves to `read-only`; seats on a disabled, unknown or mismatched instance are blocked. Interactions are bound to room, seat, policy hash and workspace anchor and fail closed on drift or expiry.
- **Secrets as references:** provider instances store secrets only as `env:NAME` / `keychain:SERVICE:ACCOUNT` references, resolved at bind time and passed only to that instance's child; literals that redaction would alter are refused at save time (`secret_literal`); env names that inject code (loader, interpreter, shell and git hooks) are refused at save time and skipped when the child environment is built (`unsafe_env`, `proc_utils.UNSAFE_ENV_NAMES`). Provider children never see other drivers' credentials or internal `CONCILE_*` variables.
- **Untrusted imports are quarantined** (§6.1); Concile's own Git calls cannot run repository-planted code (`git_utils.py`); per-seat worktrees verify patches by SHA-256 before apply.

---

## 8. Frontend (`ui/src/` — 26 acyclic TypeScript modules)

Bundled by [ui/build.mjs](../ui/build.mjs) (UTF-8 minified, build-time i18n key deduplication, MathML-only KaTeX) into one self-contained HTML artifact, `ui/dist/concile.html` (471.2 KiB in 1.3.0; budgets in `ui/budget.json`: 512 KiB total plus per-component caps for katex, marked, i18n, app and css; zero external network requests, CSP `default-src 'none'`). The build also merges `concile/i18n_shared.json`, refuses a missing locale, placeholder drift or a key defined twice, and fails when new UI text reaches a DOM text sink without `t()`.

- **Layer 0 (primitives, no internal deps):** `types.ts`, `i18n.ts` (`en` / `de` / `zh-TW`), `markdown.ts` (`marked` + MathML-only `katex` + `O(delta)` `StreamingMarkdownView`), `scroll.ts` (`follow: "end"` rAF controller), `mcp_app_bridge.ts` (zero-dependency SEP-1865 `postMessage` JSON-RPC 2.0 client), `store.ts` (typed `Store<T>` with selector subscriptions).
- **Layer 1 (shared state & pure utils):** `state.ts` (the `store` of server-derived `AppState` with its read-only view `ST` and selectors, the imperative render state `S`, `D` DOM refs, typed `H` hook registry), `utils.ts` (formatting, badges, slash parsing, blur-safe panel deferral, safe UUID/SHA-256, `openModal`/`confirmDialog`, `announce`, `focusReturner`), `banner.ts` (the one banner component), `diff_view.ts` (unified-diff parser and viewer).
- **Layer 2 (panels & actions):** `transport.ts`, `sidebar.ts`, `header.ts`, `provider_panel.ts` (instance list and the instance editor rendered from the drivers' config schemas), `banners.ts`, `slash_popup.ts`, `composer.ts`, `transcript.ts` (append-only committed DOM), `live_zone.ts` (keyed in-place streaming cards), `actions.ts` (polling, snapshot diffing, dispatch), `shell.ts`, `search.ts`, `room_io_ui.ts`, `notify.ts`, `costs.ts`.
- **Layer 3 (bootstrap):** `main.ts` wires `registerUiHooks(...)`, binds the store subscriptions (banners, notifications) and the search shortcut (Cmd+K on macOS, where Ctrl+K stays kill-line in text fields; Ctrl+K elsewhere), registers `app.ontool*` / `app.onhostcontextchanged`, and boots MCP or HTTP transport.

### 8.1 State store, features and accessibility

- **Store:** every server-derived slice (current room, room list, runs, goals, seat sessions and policies, interactions, attachments, workflows, worktrees, catalog, status error, HTTP auth) lives in `store` (`state.ts`). Writes go through `store.set(patch)` (one notification pass per write or `store.batch`; a throwing listener is reported and does not stop the others or the caller's render), reads through `ST`; `applySnapshot` builds one patch per snapshot (`snapshotPatch`, pure). Subscribers select a slice and compare it: the banners and the notifications render only when their slice changed. `S` keeps imperative render state only (caches, DOM keys, streaming cards, scroll).
- **Search (`search.ts`):** Cmd/Ctrl+K or the sidebar button opens a modal over the `search` action (debounced, room or global scope, `has_more` paging); snippets are split at U+0002/U+0003 into text nodes and `<mark>`. A hit jumps to the message (`[data-seq]`) after the dialog returned the focus; a hit in another room waits for exactly that room switch (a newer jump, a switch elsewhere or a failed load cancels it). Only the loaded history (snapshot `event_limit`) can be revealed, otherwise a toast says so.
- **Export/import (`room_io_ui.ts`):** the client pins the first reply's `exported_at`, checks that hash and size never change between chunks (a changed room fails as `changed`) and that ranges are contiguous, and verifies the SHA-256 of the joined bytes with WebCrypto before saving (fail closed without WebCrypto). Saving uses the host's `ui/download-file` in MCP mode (a refusal or cancellation is reported as an error) and a Blob link in HTTP mode. Import sends the file as one `import_room` request (the server enforces 8 MiB).
- **Notifications (`notify.ts`):** a store subscription diffs running rooms and waiting interactions (approval, user input, handover) and announces turn ends and new waits in-app (toast + live region). Browser notifications are opt-in from the header bell (the permission prompt only follows that click) and are shown only while the page is hidden. Toasts stack (at most three).
- **Cost dashboard (`costs.ts`):** sums replies, tokens and reported cost per seat and per instance from the normalized usage reply events carry (`metadata.usage`, `cost_usd` when `cost_reported`; replies without a reported cost are counted apart); no server storage, so it covers the loaded snapshot. Reply events do not name their instance; the seat's configured instance is used.
- **Diff viewer (`diff_view.ts`):** per-file `<details>` sections with +/− counts, inline or side-by-side (remembered), collapse all; files over 400 lines or 64 KiB start collapsed and are built on first opening, and Apply requires each of them to have been opened.
- **Accessibility:** landmarks (sidebar `navigation`, `main`, transcript `log` with `aria-live=off`, named live-zone `region`), one polite live region (`announce`, coalesced per task, ordered waiting > turn finished > reply > seat status), errors as `role=alert` banners, decision cards as named `group`s, the slash popup as a listbox controlled by the composer (`aria-activedescendant`), the room menu as a WAI-ARIA menu, arrow keys between conversations, tabs with a roving tabindex, `aria-pressed` segmented controls, native modal dialogs whose focus returns to the opener. `tests/test_concile_ui_a11y.py` drives roles and keyboard paths in headless Chromium.
- **Not done: SSE in HTTP mode.** HTTP mode serves long-poll (`concile_app_state` with `wait_ms`); `EventSource` cannot send the `X-Concile-Proof` header, so SSE would need the proof in the URL or a second auth scheme. Deferred.

---

## 9. Performance and architecture gates

| Gate | Where | Rule |
|---|---|---|
| **G-perf** | `tests/test_concile_bench.py` against `tests/bench_baseline.json`, harness `scripts/bench.py` | Counters (write transactions, idle wakeups), payload and write bytes gated in-process against the baseline; timings (2- and 4-seat mock turn, 2-seat × 2-round Autopilot, poll, warm catalog) gated by interleaved A/B against the baseline's commit (`scripts/bench.py --ab`), +10 % tolerance. Baseline at 1.3.0 (Apple M5 Max, Python 3.9): 2-seat turn 4.0 ms / 25 write transactions, 4-seat turn 7.8 ms / 46, Autopilot 2 × 2 10.0 ms / 52, unchanged poll 278 B, 0 idle wakeups. Rebaselines and their attribution are recorded in [REFACTORING_PLAN_v1.1.md](REFACTORING_PLAN_v1.1.md) §3 |
| **G-arch** | `tests/test_concile_arch.py`, `scripts/arch_report.py` | Provider-name literals outside `concile/providers/` only within a shrinking per-file allowlist; no function over 150 LOC except a shrinking list of existing ones (none in the turn engine); pure planning modules stay pure |
| **Import graph** | `tests/test_concile_perf.py` | Acyclic `concile/*.py` and `ui/src/*.ts` import graphs; services coupled only through ports |
| **UI budget** | `ui/budget.json`, `ui/build.mjs`, `tests/test_concile_perf.py::test_bundle_component_budgets` | 512 KiB total and per-component caps; a budget is raised only with a justification in the commit message |
| **Characterization** | `tests/test_concile_characterization.py`, `tests/fixtures/slash_corpus.json`, `tests/fixtures/dispatch_corpus.json`, `tests/replay/` | `send_message` goldens (incl. rolling waves, live steer, `/btw`), slash and dispatch corpora, replayed provider recordings stay byte-identical across refactorings |
