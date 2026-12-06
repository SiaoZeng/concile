---
name: concile-dev
description: Develop, refactor, test and release the Concile repository (stdlib-only Python MCP Apps server + single-file TypeScript UI + provider adapters for agy/Codex/Claude/Pi/ACP/Hermes). Use when changing code under concile/, concile_server.py, ui/src/, plugins/ or scripts/ in this repo, adding a provider, dispatch action, slash command or i18n string, debugging the worker/proxy, or cutting a release. Don't use for operating Concile as an end user (use the `concile` plugin skill).
---

# Concile developer workflow

## 1. Know the map before editing

| Layer | Entry points | Notes |
|---|---|---|
| MCP surface | `concile/mcp_protocol.py` (versions, `TOOLS`, `UI_RESOURCE`), `concile/jsonrpc.py` | Never hand-build JSON-RPC envelopes; use `jsonrpc.ok/err` and the named error codes. |
| Transport | `concile_server.py` (stdio proxy, CLI), `concile/worker.py` (single-owner UDS worker), `concile/http_transport.py` | The host talks to a short-lived proxy, and the proxy forwards to **one detached worker per data dir**. |
| Dispatch | `concile/server_dispatch.py` | App-only `concile_app_dispatch` actions, journaled with `client_request_id`. |
| Orchestration | `concile/orchestrator*.py`, `autopilot.py`, `workflows.py`, `scheduler.py` | `orchestrator_turns.send_message` is the turn engine. Every exit path must finalize the run, the request journal and the leases. |
| Providers | `concile/providers/` (registry, drivers, native drivers, instances), `concile/*_adapter.py`, `proc_utils.py` | The orchestrator asks the registry (capabilities, labels, access modes, adapter ids), never a provider name. Seats run on `instance` (missing → their provider's default instance). Fail-closed access policies (`resolve_*_access_policy`); never claim `read-only` without an enforcement boundary. |
| Persistence | `event_log*.py`, `ledger_*.py`, `db_schema.py` | SQLite WAL. Writes go through `_write`/`_write_quiet` (`BEGIN IMMEDIATE`). **No subprocess or network I/O inside a write transaction.** |
| UI | `ui/src/*.ts` → `ui/build.mjs` → `ui/dist/concile.html` (committed) | CSP `default-src 'none'`: no external URLs, no `eval`; the size budget is in `ui/budget.json`. |
| Packaging | `plugins/antigravity` (`${PLUGIN_ROOT}/runtime`), `plugins/codex`, `plugins/hermes`, `scripts/concile_install.py` | `scripts/install.sh` is a thin wrapper around the installer. |

## 2. Invariants (CI enforces most of them)

1. Runtime is **Python 3.9+ standard library only**. Tooling lives in `pyproject.toml` `[dependency-groups]`.
2. Module graphs stay **acyclic** and the facade budgets hold (`orchestrator.py` < 350 lines and the other caps in `tests/test_concile_perf.py::test_stage3_acyclic_module_dag_and_facade_budgets`). Provider-specific state lives in the mixins and `concile/providers/`, not in the facade.
2a. **G-arch** (`tests/test_concile_arch.py`, blocking): identifier-like provider-name literals (`codex`, `claude`, `pi`, `agy`/`antigravity`, `hermes`, `opencode`, `acp`, `*_acp`) only in `concile/providers/` or in a file of `PROVIDER_LITERAL_ALLOWLIST` (at most as often as listed); no function over 150 LOC may grow beyond `OVER_BUDGET_FUNCTIONS`, new functions stay ≤ 150 LOC (`scripts/arch_report.py`). Both tables may only shrink: lower an entry when you remove literals or split a function.
3. User-facing text goes through i18n with **all three locales** (`en`, `de`, `zh-TW`): `concile/i18n.py` for the backend, `ui/src/i18n.ts` for the UI. Keep placeholders identical.
4. **Fail closed:** on unknown or blocked policy, choose the least permissive mode; never silently escalate access; ask before raising permissions in the UI.
5. Errors are never swallowed silently. Use `from concile.log import get_logger, RateLimiter` with a module-level `logger = get_logger(__name__)` (Ruff's BLE001 only recognizes logger-named objects), log to **stderr only** (stdout carries MCP), and rate-limit logs in hot loops. Every handled failure logs at least `logger.debug("<what failed>", exc_info=True)` without changing control flow; background/critical paths log `warning` (counted ones via `warn_critical`). Exact handlers for expected states (`FileNotFoundError`, `ProcessLookupError`, `queue.Empty`, `socket.timeout`, `KeyboardInterrupt`) need no log. Ruff enforces this (`BLE001`, `S110`, `S112`); a capture-and-surface site that cannot log carries `# noqa: BLE001 - <reason>`.
6. The version is single-sourced in `concile/__init__.py`. Bump it with `python3 scripts/bump_version.py X.Y.Z`, then rebuild the UI.
7. Never commit personal paths, `*.db`, sockets or secrets.

## 3. Quality gates (run before you report done)

```bash
uvx ruff check concile concile_server.py tests scripts plugins                  # zero errors, incl. BLE001/S110/S112
/usr/bin/python3 -m compileall -q concile concile_server.py plugins scripts   # real 3.9 syntax gate
npm --prefix ui run check                                                     # tsc --noEmit + build (budget enforced)
uv run --python 3.9 --no-project --with pytest pytest tests -q                # ~2-3 min; live CLI tests are opt-in
# optional: uv run --python 3.9 --no-project --with pytest pytest tests -q --run-live
```

After you edit `ui/src/*`, commit the rebuilt `ui/dist/concile.html`; the bundle-sync test compares it byte for byte.

## 4. Recipes

- **Schema change:** never add ad-hoc `ALTER`/`PRAGMA table_info` checks to a start path. Append a new numbered migration to `MIGRATIONS` in `concile/db_schema.py` (numbers 002–007 are reserved per plan task, see `docs/REFACTORING_PLAN_v1.1.md` Anhang B); it runs once in its own `BEGIN IMMEDIATE` after an automatic backup to `<data_dir>/backups/`. Reuse `_rebuild_table` for constraint/default changes, extend `tests/test_concile_migrations.py` (fresh vs migrated fixtures must stay structurally identical), and never delete user data.
- **New dispatch action:** add it to `DISPATCH_ACTIONS` and the handler in `server_dispatch.py`, plus any new input fields in the `concile_app_dispatch` schema (`mcp_protocol.py`, `additionalProperties: false`). Validate input before the first write so rejections are journaled as `failed`, not `outcome_unknown`. Add a test to `tests/test_concile_server.py`.
- **New provider (registry, plan Anhang A):** never add provider-name branches to the orchestrator, dispatch, slash or Autopilot code; describe the provider in `concile/providers/` instead.
  1. **Driver spec** in `concile/providers/drivers.py`: a `DriverSpec` subclass with `kind`, `label`, `credential_env` (env NAMES the CLI authenticates with; other drivers' children never see them), `config_keys`/`validate_config`, `multi_instance`, `env_overlay`, and `capabilities(config)` returning a complete `Capabilities` (every field; access-mode picker entries with i18n `label_key`; only natively enforced modes in `access_modes`; negotiated fields use `NEGOTIABLE_VALUES`). Register it in `DRIVER_SPECS`, add its default instance to `DEFAULT_INSTANCES` (id = the legacy provider id of `seat.provider`) and, for a new `seat.provider` id, extend `db_schema.VALID_PROVIDERS`. A new ACP agent is usually just an `AcpFlavor` (or a stored instance of the `acp` driver with `config.command`).
  2. **Driver** in `concile/providers/`: every driver is a `driver_base.DriverBase`; the registry calls only its methods (`bind_runtime`, `bound_capabilities`, `access_policy`/`default_access_policy`, `turn_extras`, `steer`, `can_fork_session`, `fork_session`, `binary`/`probe`, `open_session`, `list_models`), never a provider name. A new provider gets a native subclass with its own `SeatSession` (examples: `providers/codex/driver.py`, `providers/pi/driver.py`, `providers/acp/session.py`) registered in `registry._NATIVE_DRIVERS` (every kind has one; there is no legacy driver path); its adapter comes from `registry.create_adapter` (the one adapter factory), or `bind_runtime` builds its own runtime (`providers/openai_http`). One-process-per-turn CLIs (claude, hermes, antigravity: `providers/oneshot_drivers.py`) share `OneShotSeatSession` and run their processes on `providers/transport/oneshot.OneShotStreamRunner` (prompt on stdin). The orchestrator reaches drivers only through `registry` (`bind_instance`, `access_policy`, `turn_extras`, `steer`, `fork_session`, `native_steering`) and `instance.open_session(seat).start_turn` (`providers.base.run_turn`).
  3. **Slash modes** per built-in command in `concile/providers/slash_modes.py` (`PROVIDER_MODES`), the catalog label key `provider.<id>` and any provider notice in `concile/i18n.py` (EN/DE/zh-TW), and the minimum CLI version in `concile/providers/compat.json`.
  4. **Adapter** (`concile/<name>_adapter.py`): `resolve_access_policy`, `list_models`, `run_turn`, `cancel`, `close`. Launch subprocesses with `popen_group_kwargs()` and `child_seat_env(driver, overlay)` (pass the driver's credential family so other drivers' credentials are scrubbed; `overlay` carries per-instance variables; if the CLI's user-level config can name further env variables, add a scanner to `proc_utils._CONFIG_SOURCES` so `own_credential_env` keeps them, never for project/workspace config), and reap them with `terminate_tree`.
  5. **Tests:** complete capabilities and no drift (`tests/test_concile_providers_contract.py`), a fake-binary test like `tests/test_concile_pi.py`, multi-instance routing if `multi_instance` (`tests/test_concile_instances.py`), and keep `tests/test_concile_arch.py` green (new provider literals belong in `concile/providers/`).
- **Provider instances:** `instance_action` (`list`, `save`, `delete`, `enable`) in `server_dispatch.py`; secrets only as `env` references (`env:NAME`, `keychain:SERVICE:ACCOUNT`; secret-like names reject literal values); default instances only change `label`/`enabled`; an instance with a running seat refuses changes (`InstanceRejected`, journaled as `failed`).
- **New i18n string:** add the key in all three catalogs. `test_concile_i18n.py` and the UI build check parity.
- **Worker debugging:** run `python3 concile_server.py --status | --drain | --undrain | --shutdown`. Structured, redacted logs of the owner process (worker/standalone/http) go to `<data_dir>/logs/concile.log` (private, rotating 5 × 5 MiB); raw stderr of the spawned worker (e.g. crashes) goes to `~/.concile/run/worker.log`. `--status` shows the log path and `critical_error_counts` (Codex reader, scheduler tick, lease heartbeat). Set `CONCILE_LOG_LEVEL=DEBUG` for more. A stale idle worker (code fingerprint mismatch) is replaced automatically on the next connect.
- **MCP App behaviour:** see the `mcp-app-development` skill. Remember that Antigravity never sends `ui/resource-teardown`, caps app tool results at 1 MiB, and allows at most 24 in-flight app calls.
- **Releasing:** run `scripts/bump_version.py`, `npm --prefix ui run build`, update `CHANGELOG.md`, run the full gates, then tag.
