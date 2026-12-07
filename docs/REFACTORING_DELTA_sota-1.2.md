# Delta-Bewertung: Refactoring-Plan v1.1 (Wellen 0+1) → Codelinie `refactor/v1.2`

- **Stand:** 2026-12-06
- **Quelle (Plan, Wellen 0+1 umgesetzt):** `/Users/jan/gh/concilev1.0.1`, Branch `refactor/v1.1` @ `367818a`, Basis `0e45d07` (v1.0.1); unmerged `refactor/v1.1-2A` @ `46faab2`.
- **Ziel (maßgeblich):** Repo `/Users/jan/gh/concile`, Integrationsbranch `refactor/v1.2` @ `9a424f2` (Worktree `/Users/jan/gh/concile-v1.2`), darin `3cda4f7` = WIP-Snapshot der Härtungsarbeit (Befund-IDs `F<n>`).
- **Grundlagen:** [REFACTORING_PLAN_v1.1.md](REFACTORING_PLAN_v1.1.md) (Wellen, Anhang A–C), [REFACTORING_ASSESSMENT_2026-12.md](REFACTORING_ASSESSMENT_2026-12.md) (P-IDs), [T3CODE_PROVIDER_PATTERNS.md](T3CODE_PROVIDER_PATTERNS.md).
- **Methode:** nur lesend gegen beide Repos (`git show/diff/merge-tree`, AST-Skripte, Grep). Probe-Merges liefen in einem Wegwerf-Klon im Scratchpad (`git merge-tree --write-tree` pro Task, Konflikt-Hunks gezählt). Aufgerufen wurden dabei nur `redact_text` aus beiden Linien (mit `PYTHONDONTWRITEBYTECODE=1`, `-I`) und `uvx ruff check` (0.17.6) auf Archiv-Kopien. Im Ziel-Repo liefen keine Tests.
- **Kennzeichnung:** *Evidenz* = verifiziert, mit `datei:zeile` im Ziel (`/Users/jan/gh/concile-v1.2` @ `9a424f2`), sofern nicht anders angegeben; *Inferenz* = daraus abgeleitet, nicht reproduziert.

---

## 0. Kernaussagen

1. **Gemeinsame Codebasis trotz getrennter Historie (Evidenz).** Der Ziel-Commit `e0bec3e` (Release v1.0.1, Vorfahr von `9a424f2`) hat für `concile/` denselben Tree wie die Quellbasis `0e45d07` (`506caac…`). Dasselbe gilt für `ui/`, `tests/`, `plugins/` und `scripts/`, nur `docs/` und die Root-Dateien weichen ab. Deshalb liefern `git cherry-pick`/`merge-tree` echte 3-Wege-Merges: Merge-Basis ist der Elterncommit des Quell-Commits, Code-identisch mit v1.0.1. Einen künstlichen Graft braucht es nicht.
2. **Das Ziel ist Wellen 0+1 inhaltlich voraus, wo es um Tooling und Version geht** (CI, `pyproject.toml`, `tsconfig.json`, Versions-Single-Source, Bundle-Budget, teilweise Logging). **Bei den P0-Security-Befunden liegt es zurück:** P0-1, P0-2, P0-3, P0-4 und P0-6 sind im Ziel unverändert offen, P0-5 nur teilweise behoben.
3. **Die Ziel-Features verschärfen genau die Strukturbefunde, die der Plan adressiert.** `send_message` ist von 1 916 auf 3 899 LOC gewachsen, `_execute` von 1 140 auf 2 789. Die stillen Swallows stiegen von 114 auf 152, die Provider-Literale von 1 289 auf 1 396. Rolling Waves laufen nach dem Rücksprung von `send_message` weiter. Damit hängen 1D (Close-Reihenfolge) und 1G (Raum-Löschen) direkt an Autopilot-Zuständen.
4. **Portierbarkeit (Evidenz aus Probe-Merges):** 0C, 0D, 0Drec und 1A mergen konfliktfrei. 1B, 1C, 1D, 1E, 1G und 0A haben 1–9 Konflikt-Hunks pro Datei. 1F (8 Hunks in `acp_adapter.py`) und 1Ha (7 Hunks in `proc_utils.py`) brauchen eine echte Neukonzeption. Den Swallow-Sweep aus 0B **nicht** portieren, sondern auf dem Zielcode neu ausführen.

---

## 1. Strukturdiff

### 1.1 Module

| Kategorie | Module | Evidenz |
|---|---|---|
| Nur im Ziel (neu) | `concile/autopilot.py` (1 091 LOC), `concile/agy_profile.py` (159), `concile/mcp_protocol.py` (207), `concile/jsonrpc.py` (52) | Dateiliste `git ls-tree` Basis vs. Ziel |
| In beiden, unabhängig entstanden | `concile/log.py`: Ziel 126 LOC (stderr/`CONCILE_LOG_FILE`, `RateLimiter`), Quelle 172 LOC (Rotating-File, Zähler) | §3, Zeile 0B |
| Entfernt / umbenannt | **keine**; das Ziel ist eine Obermenge der v1.0.1-Dateien | `diff` der Dateilisten |
| Neu im Ziel außerhalb `concile/` | `AGENTS.md`, `.agents/skills/concile-dev/SKILL.md`, `.github/workflows/ci.yml`, `pyproject.toml`, `ui/tsconfig.json`, `ui/budget.json`, `scripts/bump_version.py`, `scripts/concile_install.py`, `tests/conftest.py`, 13 neue Testdateien (u. a. `test_adapter_hardening.py`, `test_persistence_hardening.py`, `test_orchestrator_hardening.py`, `test_mcp_protocol.py`, `test_version_consistency.py`, `test_concile_rolling_autopilot.py`) | dto. |
| Nur in der Quelle (aus Wellen 0/1) | `scripts/{lint_gate,bench,arch_report,record_replay,check_plan_ownership}.py`, `.ruff-baseline.json`, `ui/bundle-budget.json`, `ui/check-bundle.mjs`, `tests/replay/**`, 15 neue Testdateien | `git diff --name-only 0e45d07 refactor/v1.1` |

LOC `concile/*.py` + `concile_server.py`: Basis 30 915, Quelle 33 258, Ziel 37 952. Testfunktionen: Basis 306, Quelle 493, Ziel 488.

Stärkste Änderungen im Ziel gegenüber v1.0.1 (`git diff --numstat e0bec3e HEAD`): `orchestrator_turns.py` +2417/−235, `agy_adapter.py` +886/−105, `acp_adapter.py` +492/−63, `hermes_adapter.py` +459/−49, `orchestrator_cancel.py` +364/−47, `concile_server.py` +172/−321 (MCP-Schema nach `mcp_protocol.py` ausgelagert). Unverändert gegenüber v1.0.1 sind `codex_recovery.py`, `cron_expr.py`, `execution_ledger.py`, `ledger_common.py`, `ledger_goals.py`, `orchestrator_common.py`, `orchestrator_goals.py`, `orchestrator_slash.py` und `scheduler_admission.py`.

### 1.2 God-Functions (AST, `end_lineno − lineno + 1`)

| Funktion | Basis `0e45d07` | Quelle `367818a` | Ziel `9a424f2` (Datei:Zeile) |
|---|---|---|---|
| `OrchestratorTurnsMixin.send_message` | 1 916 | 1 933 | **3 899** (`orchestrator_turns.py:258`) |
| └ `_execute` (Closure) | 1 140 | 1 140 | **2 789** (`orchestrator_turns.py:1327`) |
| └ `_run_seat` (Closure) | 931 | 931 | **1 337** (`orchestrator_turns.py:1331`) |
| `CodexAppServerClient.run_turn` | 586 | 586 | 611 (`codex_adapter.py:1122`) |
| `CodexAdapter.run_turn` | 215 | 217 | 215 (`codex_adapter.py:2135`) |
| `ClaudeCodeAdapter.run_turn` | 461 | 461 | 469 (`claude_adapter.py:287`) |
| `AgyAdapter.run_turn` | 460 | 460 | 546 (`agy_adapter.py:1901`) |
| `AgyAdapter._invoke` | 406 | 406 | 470 (`agy_adapter.py:1973`) |
| `AgyAdapter._run_warm_slot_turn` | 305 | 305 | 424 (`agy_adapter.py:1318`) |
| `AgyAdapter.run_acp_turn` | — | — | 179 (`agy_adapter.py:865`) |
| `HermesAdapter.run_turn` | 296 | 296 | 308 (`hermes_adapter.py:700`) |
| `AcpClient.run_turn` | 198 | 217 | 248 (`acp_adapter.py:1690`) |
| `AcpAdapter.run_turn` | 77 | 78 | 79 (`acp_adapter.py:2124`) |
| `PiRpcClient.run_turn` | 161 | 183 | 171 (`pi_adapter.py:849`) |
| `PiAdapter.run_turn` | 122 | 125 | 144 (`pi_adapter.py:1181`) |
| `_handle_concile_slash` | 562 | 562 | 562 (`orchestrator_slash.py:66`, Datei unverändert) |
| `_execute_app_dispatch` | 469 | 50 (+ `_execute_room_action` 417, Split durch 1G) | 480 (`server_dispatch.py:192`) |
| `evaluate_autopilot_round` | — | — | **583** (`autopilot.py:357`) |

Funktionen > 150 LOC (alle Ebenen, Quell-`scripts/arch_report.py`): Basis 34, Quelle 35, Ziel 42.

Rekursion (Evidenz): Folgerunden des Autopiloten rufen `send_message` erneut auf, mit `_inline_execute=True` und `_rolling_detach` (`orchestrator_turns.py:3634`, `4075`, `2955-2957`).

### 1.3 Provider und Transporte

`VALID_PROVIDERS` ist identisch zu v1.0.1 (`db_schema.py:59`): `antigravity, codex, claude, hermes, opencode, pi, acp, hermes_acp`. Neu sind Transporte und Fähigkeiten:

| Provider-ID | Adapter | Transporte im Ziel | Neu ggü. v1.0.1 (Evidenz) |
|---|---|---|---|
| `antigravity` | `AgyAdapter` | stream-json One-Shot (Prompt per argv), Warm-Slot-Prozesse, **natives `agy acp`** über eingebettete `AcpClient(provider_id="agy_acp")` | ACP ist Default bei echter Installation (`agy_adapter.py:735-745`, `:744`, `:851-858`), Lean-`GEMINI_HOME` (`agy_profile.py:106`), Prompt-Steering ab agy 1.5.0 (`agy_profile.py:23`, `acp_adapter.py:263-277`), Background-Task-Tracking (`agy_adapter.py:407-414`), eigener ACP-Client-Pool mit 16 Plätzen (`agy_adapter.py:761`) |
| `codex` | `CodexAdapter` | app-server JSON-RPC (geteilt), exec-Fallback | Per-Message-Isolation im Reader (F06, `codex_adapter.py:582-592`) |
| `claude` | `ClaudeCodeAdapter` | stream-json | Resume-ID-Validierung (F33) |
| `hermes` | `HermesAdapter` | One-Shot | Seat-Feld `hermes_provider` (`db_schema.py:147-151`) |
| `hermes_acp` | `AcpAdapter("hermes_acp")` | ACP | unverändert |
| `opencode` | `AcpAdapter("opencode")` | ACP | Mid-Turn-Steering über `_meta.steering` (`acp_adapter.py:1650-1690`) |
| `pi` | `PiAdapter` | JSON-Line-RPC | Ein aktiver Tracker pro Client (F05, `pi_adapter.py:1224`), `agent_settled` (`pi_adapter.py:739`) |
| `acp` | `AcpAdapter("agy_acp")` | ACP (`agy acp`) | doppelt zum nativen ACP-Pfad von `antigravity` (*Inferenz:* zwei Wege zum selben Binary) |

Querschnittlich neu: `ProgressDeadline` (soft/hard/idle, unbegrenzte Turns). Sie liegt in `redaction.py:126-218` und wird von allen Adaptern genutzt. Dazu kommen Auto-Live-Steer (`orchestrator_turns.py:451-512`), `/btw`-Sidecar und -Fork (`orchestrator_turns.py:894`, `1436-1451`, `1725-1733`) sowie Auto-Compact nur für `codex`/`antigravity` (`autopilot.py:25`).

### 1.4 DB-Schema

Exakter DDL-Vergleich (AST-Extraktion von `_SCHEMA_SQL`, `_*_COLUMN_MIGRATIONS` und `_POST_MIGRATION_INDEXES`, Basis vs. Ziel) und Vergleich des Workflow-Schemas (`workflows.py`):

| Objekt | Nur im Ziel | Evidenz |
|---|---|---|
| `rooms.auto_mode` | `TEXT NOT NULL DEFAULT 'off'` (Werte `off/consensus/complete`) | `db_schema.py:397`, `VALID_AUTO_MODES` `db_schema.py:64` |
| `rooms.auto_max_rounds` | `INTEGER NOT NULL DEFAULT 12` (geklemmt 1–50) | `db_schema.py:398`, `event_log_rooms.py:97-99` |
| `rooms.auto_compact` | `INTEGER NOT NULL DEFAULT 1` | `db_schema.py:399` |
| sonstige Tabellen/Spalten/Indizes | **keine**. `_SCHEMA_SQL` ist identisch, die drei Spalten existieren nur als Ad-hoc-`ALTER` (nicht im `CREATE TABLE rooms`). | DDL-Diff leer bis auf `_ROOM_COLUMN_MIGRATIONS` |
| Goals, Schedules, Workflows, Interactions | keine Schemaänderung; `ledger_goals.py`, `cron_expr.py` (Statusmengen) unverändert | — |
| JSON-Felder (kein DDL) | `seat_configs_json`: `config_error`, `requested_provider`, `hermes_provider`, `custom_handle` (`db_schema.py:124-170`); `runs.seat_states_json`: `partial_event_id`, `checkpoint_seq` über `persist_seat_partial_checkpoint` (`event_log_runs.py:225-268`); Run-Metadatum `slash` | Diff `event_log_runs.py` |
| Versionierung | `PRAGMA user_version` nie gesetzt (wie v1.0.1) | Grep `user_version` leer |

Defaults mit Sicherheitsrelevanz (Evidenz): `rooms.default_access_mode DEFAULT 'full-access'` (`db_schema.py:191`, `:386`), Fallback für unbekannte gespeicherte Werte `"full-access"` (`event_log_rooms.py:78`), `create_room(default_access_mode="full-access")` (`event_log_rooms.py:640`). Neu im Ziel: Default-Seats `turbo`/`full-access` (`db_schema.py:80`, `:90`, `:100`, `:110`). Das ist eine bewusste Produktentscheidung (Commit `5d6b3cb` „default Turbo“).

### 1.5 Version

Die einzige Quelle ist `concile/__init__.py:5` (`__version__ = "1.1.0"`). Abgeleitet sind `mcp_protocol.py:47`, `http_transport.py:20`, `codex_adapter.py:499`, `acp_adapter.py:59` und die UI über `ui/build.mjs:213-233` (`__CONCILE_VERSION__`). Manifeste schreibt `scripts/bump_version.py` (Hermes-YAML, Antigravity/Codex-Plugin-JSON, `ui/package.json`, Lockfile). Die Konsistenz prüft `tests/test_version_consistency.py`. Die Quelle steht dagegen bei `1.0.2`, an rund 10 Stellen manuell gesetzt (`cd30c08`).

### 1.6 Hygiene-Kennzahlen (AST, gleiche Definition für alle drei Stände)

| Metrik | Basis | Quelle | Ziel |
|---|---|---|---|
| `except Exception/BaseException/bare` | 200 | 193 | 268 |
| davon nur `pass`/`continue` (still) | 114 | **0** | **152** (30 in `orchestrator_turns.py`, 28 in `agy_adapter.py`, je 19 in `acp_adapter.py`/`codex_adapter.py`, 14 in `pi_adapter.py`) |
| Module mit `get_logger` | 0 | 22 | 13 |
| String-Literale mit Provider-Namen (Quell-`arch_report`) | 1 289 in 22 Dateien | 1 450 in 23 | 1 396 in 26 |

### 1.7 Tooling

| Aspekt | Quelle (Welle 0) | Ziel |
|---|---|---|
| CI | macOS, Python 3.9, Actions per SHA gepinnt, Jobs G-test/G-lint/G-ui, schlägt fehl bei übersprungenen UI-Tests | ubuntu+macOS × 3.9/3.13 (+3.12), Actions per Tag (`@v7`), Jobs lint/python-tests/ui; UI-Tests im `ui`-Job per `-k`-Filter (`.github/workflows/ci.yml`) |
| Ruff | 0.17.6 gepinnt, `E4,E7,E9,E501,F,W,B,BLE001,S110,S112`, Baseline-Ratchet (`scripts/lint_gate.py`) | `F,E9,B,PLE,PLW0120,RUF100,T10,EXE`, Zeilenlänge 140, keine Baseline, Nullfehler-Gate (`pyproject.toml`). **Am Tip rot:** `tests/test_mcp_protocol.py:109` RUF100 (Evidenz: `uvx ruff check` auf Archiv-Kopie) |
| `pyproject.toml` | minimal, `tool.uv.managed=false` | Paketmetadaten, `dynamic version`, `[dependency-groups]`, pytest-`--strict-markers`, mypy |
| `tsconfig` | strict + `noImplicitReturns/Override`, `noUnused*`, `alwaysStrict:false` | strict, ohne `noUnused*` (`ui/tsconfig.json`) |
| UI-Pins | exakt (`marked 15.0.12`, `esbuild 0.25.12`, `typescript 5.9.3`), `katex 0.19.1` (GHSA-238p-pmpm-9mq7, `f76e293`), `engines` | Caret-Ranges, `katex 0.16.47`, kein `engines` (`ui/package.json`) |
| Bundle-Budget | `ui/bundle-budget.json`: gesamt 512 KiB + Komponenten | `ui/budget.json`: `maxBundleBytes 450560`, geprüft in `ui/build.mjs:258-260`; Bundle 412 851 B |
| Live-Tests | — | Opt-in `--run-live` (`tests/conftest.py`) |

---

## 2. Befunde aus dem Assessment im Ziel

Status-Legende: `offen` · `behoben (wie)` · `teilweise` · `anders gelöst` · `nicht anwendbar`.

| ID | Status im Ziel | Evidenz im Ziel | Anmerkung |
|---|---|---|---|
| P0-1 Redaction-Lücken | **offen** | Probe mit 12 Secret-Formen: alle 12 ungeschwärzt (AWS, JSON `api_key`/`password`, `github_pat_`, `glpat-`, `sk_live_`, `hf_`, `npm_`, `ya29.`, `postgres://u:pw@`, `AccountKey=`, `Cookie:`); in der Quelle alle 12 geschwärzt | `redaction.py` im Ziel nur um `ProgressDeadline` erweitert (`redaction.py:126-218`) |
| P0-2 (→P1) Volle Env an Children | **offen** | `proc_utils.py:64-70` `child_seat_env(extra)` = `dict(os.environ)`; der Worker setzt `CONCILE_DATA_DIR` in die Env (`worker.py:1048-1050`), Seats erben ihn | Neue Aufrufer mit Overlay: `agy_adapter.py:1395`, `:2022` (`lean_env`) |
| P0-3 `delete_room` ohne Fencing | **offen, verschärft** | `server_dispatch.py:226-242` (Stop ohne Warten, Swallows `:233-234`, `:239-240`) | Rolling Waves und Autopilot-Koordinator laufen nach `stop_room_run` weiter, bis sie den Cancel sehen (§4.3 T-2) |
| P0-4 Patch-Preview abgeschnitten | **offen** | `ui/src/banners.ts:329` `bodyText.slice(0, 8000)` ohne Hinweis | — |
| P0-5 Git-Härtung | **teilweise** | behoben: Env-Scrub der Redirect-Variablen inkl. `GIT_EXTERNAL_DIFF`, `GIT_OPTIONAL_LOCKS=0`, `GIT_TERMINAL_PROMPT=0`, `core.fsmonitor=false`, `stdin=DEVNULL` (`git_utils.py:31-44`, `52-57`, `72-81`). Offen: Hooks bewusst aktiv (`git_utils.py:15-18`), `worktree_manager.py:739` `diff --binary <base>` ohne `--no-ext-diff/--no-textconv/--no-color`/Präfixe, `worktree_manager.py:806` dto., kein `--end-of-options` | `workspace_evidence.py:210-211` war schon in v1.0.1 korrekt |
| P0-6 Clickjacking | **offen** | CSP `http_transport.py:125` ohne `frame-ancestors`, kein `X-Frame-Options` | — |
| 1G-Neubefund `default_access_mode` fail-open | **offen** | `db_schema.py:191`, `:386`, `event_log_rooms.py:78` (Fallback `full-access` für unbekannte Werte), `orchestrator_catalog.py:607` (Raum-Wiederauferstehung über `ensure_room`) | Widerspricht der eigenen Ziel-Regel „never fall back to a more permissive access mode“ (`AGENTS.md`) |
| P1-1 Keine Leitplanken | **weitgehend behoben** | CI (`.github/workflows/ci.yml`), Ruff, `tsconfig` strict, Bundle-Budget, Version-Test | Rest: Caret-Pins, Actions per Tag, Ruff-Gate am Tip rot, UI-Tests im `python-tests`-Job weiter still übersprungen (Inferenz: kein `node_modules` dort) |
| P1-2 Logging / Swallows | **teilweise** | `log.py` vorhanden (stderr, `RateLimiter`); kritische Pfade geloggt: Codex-Reader pro Nachricht isoliert (`codex_adapter.py:582-594`), Lease-Heartbeat (`orchestrator.py:274-276`), Scheduler pro Zeile isoliert (Diff `scheduler.py`, `_settle_one_dispatch`). Offen: 152 stille Swallows, keine Fehlerzähler, kein Rotations-/Datei-Log mit Rechten, Traceback nicht redigiert (`log.py:49-62`) | — |
| P1-3 Schema-Versioning | **offen** | kein `user_version`; Ad-hoc-ALTER `event_log.py:316-326`, `workflows.py:198` | Weitere ALTERs hinzugekommen (`auto_*`) |
| P1-4 Unbegrenztes Wachstum / Doppelspeicherung | **offen, leicht verschärft** | `runs.seat_states_json` weiterhin vollserialisiert (`event_log_runs.py:262`, Flush 250 ms `:34`); zusätzliche Partial-Checkpoint-Events (`event_log_runs.py:225-268`) | Kein VACUUM, Backup oder `integrity_check` |
| P1-5 Prozess-Leaks | **teilweise** | Pi ungebundener Client wird geschlossen (F04, `pi_adapter.py:1316-1325`); Gruppen-Reaping nach Leader-Exit (F01, `proc_utils.py:136-176`, `229-239`). Offen: `close()` von Claude/Hermes ohne `wait=True` (`claude_adapter.py:278-285`, `hermes_adapter.py:691-698`), keine EPERM/ESRCH-Unterscheidung, kein atexit-Eskalator | — |
| P1-6 `close()`-Reihenfolge | **teilweise** | `orchestrator.py:289-335`: Scheduler-Stopp und Run-/Autopilot-Cancel kommen jetzt zuerst; aber Adapter werden **vor** dem Flush geschlossen (`:323-328`), und `_coord_pool`/`_pool.shutdown(wait=False)` ohne `cancel_futures` (`:334-335`), keine Admission-Sperre | Durch Rolling Waves verschärft (§4.3 T-1) |
| P1-7 Pi-Settlement-Heuristik | **teilweise** | `agent_settled` wird ausgewertet (`pi_adapter.py:739-742`), `willRetry` respektiert (`:737`), Compaction setzt zurück (`:716-717`); der **80-ms-Fallback nach `agent_end` bleibt** (`pi_adapter.py:933-936`), keine `get_state`-Probe, kein Generationszähler | — |
| P1-8 ACP-Updates nach Settlement verworfen | **offen, relevanter** | `acp_adapter.py:1052-1053` (`if tracker is None: return`) | Native `agy acp` ist jetzt Default-Transport für `antigravity`; agy-Hintergrundprozesse treffen damit genau diesen Pfad (Inferenz) |
| P2-1 Provider-Abstraktion | **offen, verschärft** | Provider-Literale 1 396 in 26 Dateien; neue Tabellen `AUTO_COMPACT_NATIVE_PROVIDERS` (`autopilot.py:25`), Live-Steer-Kette (`orchestrator_turns.py:467-477`), `_adapter_for`-Ausnahme `orchestrator.py:187` | — |
| P2-2 Turn-Pipeline | **offen, stark verschärft** | `send_message` 3 899 LOC, rekursiv (§1.2) | — |
| P2-3 Mixins | **offen, verschärft** | zusätzlicher geteilter `self`-Zustand: `_autopilot_sessions`, `_active_seats`, `_autopilot_rolling_grace_s`, `_coord_pool` | — |
| P2-4 Shared Infrastruktur | **offen, verschärft** | O(n²)-Join bleibt (`codex_adapter.py:343`); vier 16er-Pools (`pi_adapter.py:1044`, `agy_adapter.py:755`, `:761`) plus ACP | — |
| P2-5 Typisierte Dispatch-API | **teilweise** | Tool-Schemas zentral mit `additionalProperties: false` (`mcp_protocol.py:71`, `109`, `127`, `187`), Aktionsliste `server_dispatch.py:29-33`, Vorprüfung `server_dispatch.py:175-190`; keine Schema-Validierung am Eingang, `_execute_app_dispatch` 480 LOC | — |
| P2-6 State-Machines | **offen** | Statusmengen unverändert; neu ist der CAS-Guard `update_run_seat(only_if_status=…)` (`event_log_runs.py`, Aufrufer `orchestrator_turns.py:1245`, `3753`, `orchestrator_cancel.py:185`) | §4.1 2B |
| P2-7 Scheduler | **teilweise** | Poison-Row-Quarantäne nach `needs_reconcile` und Isolation pro Zeile (`scheduler.py:560-628`). Offen: UTC (`cron_expr.py:150-152`), PID-Liveness (`scheduler.py:564`), `budget_json`-Claim | — |
| P2-8 `workflows.py` | **offen** | 1 789 LOC; Assert → `WorkflowError` (F19, `workflows.py:1270-1274`) | — |
| P2-9 Slash-Commands | **offen** | `orchestrator_slash.py` byte-identisch zu v1.0.1 | — |
| P2-10 Compat-Fragilität | **teilweise** | AGY-Prompt-argv: übergroße Prompts werden abgelehnt (F07, `agy_adapter.py:1953`); Default-Transport ACP überträgt den Prompt per JSON-RPC. Offen: keine Versionsprüfung, `_PROVIDER_MIN_VERSIONS` nur Anzeige (`slash_commands.py:99-106`) | — |
| P2-11 Usage/Kosten | **offen** | Usage-Limit per Regex auf Fehlertext (`autopilot.py:74-80`, `136`) statt normalisierter Klassifikation | — |
| P2-12 i18n | **teilweise** | TS-Key-Parität beim Build (`ui/build.mjs:191`), Paritätstest neuer Adapter-Keys (`tests/test_adapter_hardening.py:464`); die zh-TW-Drift „提示模板“ ist nicht mehr auffindbar. Offen: 4 Quellen, Labels inline | — |
| P2-13 UI-Zustand | **offen** | `banners.ts` umgebaut (+292/−463), Singletons bleiben | — |
| P3.1 Version an ≥ 10 Stellen | **behoben** (Single Source + `bump_version.py` + Test) | §1.5 | Plan 5C (Version) entfällt |
| P3.2 Tests nach Phasen benannt | **offen** | neue Namen u. a. `test_concile_toyota_rca_pr9.py` | — |
| P3.3 Kapazitäten hartkodiert | **offen** | `orchestrator.py:135-136` (16/24), `worker.py:384` (64), weitere 16er-Pools | — |
| P3.4 `f.result()` ohne Timeout | **offen** | `orchestrator_catalog.py:483-487` | — |
| P3.5 ACP `elicitation/create` → `-32601` | **offen** | `acp_adapter.py:982-995` | — |
| P3.6 Steer-Fallback `"codex"` | **offen** | `orchestrator_cancel.py:214`, `:292` | — |
| P3.7 stdio-Thread pro Call / handgebaute Envelopes | **teilweise** | gebundener Pool (`concile_server.py:484-496`), `jsonrpc.ok/err` (`jsonrpc.py:27-40`); `worker.py` enthält noch 19 handgebaute Envelopes | — |
| P3.8 Dedup-LRU ohne Wirkung | **offen** | `ledger_interactions.py:31-33`, `75` | — |
| P3.9 `_write_quiet` | **offen** | `event_log.py:160-163` | — |
| P3.10 FK `request_dedup` | **offen** | DDL unverändert (`db_schema.py:327-341`) | — |
| P3.11 Toter Read-only-Code | **anders gelöst (AGY)** | AGY-Read-only verifiziert und freigeschaltet (`agy_adapter.py:211`ff., `enforcement: agy_sandbox_settings_deny`); ACP und Claude nicht geprüft | — |
| P3.12 `base_commit` ungeprüft | **offen** | `worktree_manager.py:543-544` | — |
| P3.13 Attachment-Preview-Escaping | **offen** | `attachments.py:237` | — |
| P3.14 UI-Accessibility | **teilweise** | Raumzeilen mit `role=button`/`tabIndex` (`ui/src/sidebar.ts:237-238`); `aria-live` und Combobox nicht nachgewiesen | — |
| P3.15 `ui/package.json` Caret, kein `engines` | **offen** | `ui/package.json` | dazu `katex 0.16.47` (§1.7) |

---

## 3. Task-Tabelle Wellen 0, 1 und 2A

Spalte **Probe-Merge**: `git merge-tree --merge-base=<Task-Merge>^1 <Ziel-Tip> <Task-Merge>`. Die Zahlen in Klammern sind Konflikt-Hunks; „seq.“ heißt nach Vorab-Anwendung der Vorgänger-Tasks der Quelle (0C → 0Cab, 0D → 0Drec/1E/1F) inklusive direkter Commits (`ebf3045`, `1e4b9e6`, `c2a29ba`).

| Task (Commits) | Was das Ziel schon hat | Probe-Merge | Port-Aktion | Merge-Regel / Begründung |
|---|---|---|---|---|
| **0A** CI/Tooling (`0427b30`, `f76e293`, `367818a`, `.ruff-baseline` aus `6808c97`) | CI-Matrix, `pyproject.toml`, `tsconfig.json`, `ui/budget.json`, Version-Test | Konflikte `ci.yml`(3), `pyproject.toml`(1), `ui/package.json`(2), `ui/package-lock.json`(1), `ui/tsconfig.json`(2); `367818a`: `ci.yml`(2), `test_concile_perf.py`(1), `package.json`(1) | **zusammenführen** | Ziel-Dateien sind Basis (Paketmetadaten, Matrix, Skriptnamen `check` = tsc+build, wie in `AGENTS.md` referenziert). Aus der Quelle übernehmen: SHA-Pinning der Actions, exakte UI-Pins + `engines`, **`katex 0.19.1`** (Security), `noUnused*`/`noImplicitReturns`/`noImplicitOverride` als Ratchet (erst prüfen, ob `tsc` auf Ziel-`ui/src` grün bleibt), Check „UI-Tests dürfen nicht skippen“. Komponenten-Budgets als Erweiterung von `ui/budget.json` (`maxBundleBytes` bleibt Gesamtbudget, neu `components`), Prüfung in `ui/build.mjs`; `ui/bundle-budget.json`/`check-bundle.mjs` entfallen. Ruff: Ziel-Regelset bleibt Nullfehler-Gate, `scripts/lint_gate.py` nur als Ratchet für `BLE001/S110/S112`, bis der Sweep (SW) durch ist; danach in `select`. |
| **0B** Logging + Sweep (`446746e`, `6808c97`) | `log.py` (stderr, `CONCILE_LOG_FILE`, `RateLimiter`), Logger in 13 Modulen, kritische Pfade geloggt | 13 Dateien mit Konflikten, u. a. `log.py`(2), `agy_adapter.py`(4), `orchestrator.py`(3), `orchestrator_turns.py`(3), `scheduler.py`(3), `worktree_manager.py`(3) | **zusammenführen** (`log.py`) + **anpassen** (Sweep neu ausführen) | `log.py`: Ziel-API bleibt (`get_logger`, `configure_logging`, `RateLimiter`, `propagate=False`, Level `OFF`), weil 13 Zielmodule und die Fixture `capture_concile_log` davon abhängen. Aus der Quelle hinzu: `RedactingFormatter` für den ganzen gerenderten Record inkl. Traceback (ersetzt `_RedactingFilter`, der nur `getMessage()` redigiert, `log.py:49-62`); `setup_logging(data_dir)` nur für den Owner-Prozess mit privatem Rotating-Handler (0700/0600, Symlink-Abweisung); `critical_error_counts` in `worker/status`. Sweep **nicht cherry-picken**: Das Ziel hat 152 andere Fundstellen. Neu ausführen nach dem Muster aus `446746e`, für Hot-Loops mit `RateLimiter`. Codex-Reader: die Per-Message-Isolation des Ziels (F06) ist besser als unsere Loop-Warnung und bleibt. |
| **0C** Bench (`0090cba`, `ebf3045`) | nichts Vergleichbares (nur Einzel-Asserts in `test_concile_perf.py`) | **sauber** | **portieren** | Dateien: `scripts/bench.py`, `scripts/arch_report.py`, `tests/test_concile_bench.py`, `tests/bench_baseline.json`. Baseline **neu** auf `9a424f2` erfassen; die Werte von `0e45d07` gelten nicht (andere Codelinie). |
| **0Cab** A/B-Timing (`9759015`) | — | seq.: nur `docs/REFACTORING_PLAN_v1.1.md`(0, modify/delete) | **portieren** | Den Plan-Hunk verwerfen; Baseline-Commit = Ziel-Commit. |
| **0D** Replay + Charakterisierung (`c728e87`, `1e4b9e6`, `c2a29ba`) | — | **sauber** | **portieren**, Goldens **anpassen** | Harness, Fixtures und Recorder 1:1. Die Golden-Sequenzen in `tests/replay/golden/*.json` auf Ziel-`send_message` **neu erzeugen** und den Diff manuell prüfen: Autopilot-Footer, Housekeeping-Notes und Live-Steer bei genau einem beschäftigten Seat ändern die Sequenzen (Inferenz aus `orchestrator_turns.py:451-512`, `event_log_runs.py` `_is_housekeeping_system_note`). Fehlende Szenarien ergänzen: Rolling Wave mit 2 Seats, Live-Steer, `/btw`-Sidecar. |
| **0Drec** echte Aufnahmen (`0af409b`) | — | seq.: **sauber** | **portieren**, teils neu aufnehmen | `agy`-stream-json-Aufnahmen prüfen: Ziel-AGY nutzt Lean-`GEMINI_HOME` und andere Argumente, `expect_outbound` kann abweichen. Der native ACP-Pfad läuft über `AcpClient` in `acp_adapter` und wird vom Patch auf `agy_adapter.subprocess` nicht erfasst; dafür ein eigenes `agy_acp`-Szenario über `AgyAdapter(prefer_acp=True)`. |
| **1A** Redaction (`2d64421`) | nichts (Lücken offen) | **sauber** | **portieren** | `concile/redaction.py`, `tests/test_concile_redaction_corpus.py`. `ProgressDeadline` im selben Modul bleibt unberührt (Verschiebung in 3A). |
| **1B** Git-Härtung (`4a4022f`) | Env-Scrub, `fsmonitor`, `stdin`, `OPTIONAL_LOCKS` (F08-Tests) | `git_utils.py`(6), `workspace_evidence.py`(3), `worktree_manager.py`(1) | **zusammenführen** | Vereinigung: Allowlist-Scrub der Quelle + `GIT_OPTIONAL_LOCKS=0` des Ziels; `diff_patch()`-Pins, `--end-of-options`, `validate_commit_id`, `apply --whitespace=nowarn` aus der Quelle. **Hooks:** Die Quelle deaktiviert sie (`core.hooksPath=/dev/null`), das Ziel lässt sie bewusst an (`git_utils.py:15-18`). Empfehlung: deaktivieren (fail closed, P0-5), Entscheidung beim Nutzer (§6). Den Ziel-Test `tests/test_persistence_hardening.py:241-271` anpassen: Er prüft exakt `argv[1:3] == ["-c","core.fsmonitor=false"]`. |
| **1C** HTTP + Patch-Preview (`868286c`, `d50b18d`) | nichts | `http_transport.py`(1), `ui/src/banners.ts`(9); `d50b18d` sauber | **portieren** (mit Konfliktauflösung) | `banners.ts` ist im Ziel stark umgebaut; Preview-Block (`banners.ts:315-331`) neu einsetzen. `d50b18d` ist relevant, weil das Ziel ebenfalls auf 3.9 läuft. i18n-Keys über das Ziel-Build prüfen lassen (`build.mjs:191`). |
| **1D** Prozess-Lebenszyklus + Env (`719b6b2`) | F01-Gruppen-Reaping, `remember_process_group`, `validate_resume_id` (F33), teilweise `close()`-Reihenfolge | `proc_utils.py`(2), `agy_adapter.py`(3), `claude_adapter.py`(2), `hermes_adapter.py`(2), `orchestrator.py`(1) | **anpassen** | `proc_utils`: F01-Orphan-Reaping und `validate_resume_id` des Ziels behalten, dazu aus der Quelle `child_seat_env(driver, overlay)`, ESRCH/EPERM, Zombie-Behandlung, atexit-Eskalator, `run_probe`. Ziel-Overlays `lean_env` → `child_seat_env("antigravity", overlay=lean_env)` (`agy_adapter.py:1395`, `:2022`). **`close()` (Anhang C.5) um Autopilot erweitern:** Admission zu → Scheduler-Stopp → Cancel von `_inflight_runs` **und** `_autopilot_sessions` + `wakeup_cb` → begrenztes Warten auf Koordinator-Loops (`_coord_pool`) und Wellen (`_pool`) → beide Pools `shutdown(cancel_futures=True)` → Flush → Adapter → Leases → Log. Durch `cancel_futures` verworfene Wellen hinterlassen Runs im Status `running`, die das Start-Reaping zu `interrupted` macht; im Test absichern. **Facade-Budget:** `orchestrator.py` muss < 350 Zeilen bleiben (`test_concile_perf.py`, Stage-3-Test). Basis 305 + Quelle +41 + Ziel +30 ≈ 376 (Inferenz), daher die Close-Logik in ein neues `concile/orchestrator_lifecycle.py` auslagern. |
| **1E** Pi (`66bd61d`) | F04 (unbound close), F05 (ein Turn pro Client), `agent_settled`, `ProgressDeadline` | seq.: `pi_adapter.py`(3) | **anpassen** | Settlement-Probe und Generationszähler der Quelle ersetzen den 80-ms-Fallback (`pi_adapter.py:933-936`). `ProgressDeadline`-Schleife, F05-Guard und `on_status` des Ziels bleiben. Auto-Live-Steer behandelt `pi` immer als steerbar (`orchestrator_turns.py:467`); deshalb ist „Steer während Compaction“ (Quelle) Pflicht-Replay. Versionsschwellen gegen `_PROVIDER_MIN_VERSIONS["pi"] = "1.6.0"` (`slash_commands.py:105`) prüfen; der Legacy-Zweig < 0.80.4 ist dann praktisch tot und kann entfallen. |
| **1F** ACP-Fortsetzung + Elicitation (`50fe1a2`) | Prompt-Steering (`_meta.steering`, `steersWithPrompt`), F23-Connect-Lock, asynchrone Permission-Threads; AGY nutzt `AcpClient` intern | seq.: `acp_adapter.py`(8) | **anpassen** | (1) Fortsetzungs-Turns gelten auch für die **von `AgyAdapter` gebauten** `AcpClient(provider_id="agy_acp")` (`agy_adapter.py:851-858`). Ohne Handler-Weiterleitung über `AgyAdapter.set_continuation_handler` greift das Flag (`POST_SETTLE_CONTINUATION_PROVIDERS` enthält `agy_acp`), aber die Ausgabe hat kein Ziel; Handler daher durch `AgyAdapter` durchreichen. (2) Das Ziel ersetzt den Tracker beim Prompt-Steering durch einen neuen `session/prompt` während des aktiven Turns (`acp_adapter.py:1665-1678`, `1802-1803`). Unsere „superseded“-Regel gilt nur nach Settlement; im Test sicherstellen, dass ein Steering-Prompt **während** eines Turns keine Fortsetzung beendet oder öffnet. (3) Elicitation: `initialize` muss `clientCapabilities.elicitation.form` melden (aus 1Ha); der Fail-closed-Zweig `-32601` (`acp_adapter.py:982-995`) bleibt für fs/terminal. (4) Fortsetzungs-Antworten müssen Housekeeping-Filter und Autopilot-Signale berücksichtigen: Eine Fortsetzung während einer laufenden Autopilot-Session als Late Result einspeisen (`late_result_handles`, `orchestrator_turns.py:1652`), statt als losgelösten Seat-Proposal zu persistieren. |
| **1G** Raum-Löschen + fail-closed Default (`07dda19`) | nichts | `server_dispatch.py`(2) | **anpassen** | `wait_room_idle` muss zusätzlich warten, bis `room_id` aus `_autopilot_sessions` verschwunden ist, keine `_active_seats`-Keys mit Raumpräfix mehr existieren und keine offenen Wellen-Futures bleiben. `stop_room_run` cancelt Autopilot-Sessions bereits (`orchestrator_cancel.py:527-548`). Die Fence-Prüfung muss **vor** dem Auto-Live-Steer-Rücksprung (`orchestrator_turns.py:451`) und in `_submit_rolling_wave` (verschachteltes `send_message`, `:2955`) greifen. Attachment-Kaskade (`cleanup_room_attachments`) bleibt erhalten (in der Quelle `server_dispatch.py:301` vorhanden). |
| **1Ha** Env überall + ACP-Wiring (`d5e4688`) | — | `proc_utils.py`(7), `acp_adapter.py`(2), `codex_adapter.py`(2), `pi_adapter.py`(2), `orchestrator.py`(1) | **anpassen** (nach 1D/1E/1F, seriell) | `canonical_driver` deckt `agy_acp → antigravity` ab; zusätzlich die Ziel-Aufrufer `agy_adapter.py:1195`, `acp_adapter.py:2082`. opencode-Steering über `_session/steering` mit Ziel-`steer_session` (`acp_adapter.py:1650-1690`) zusammenführen: Die Fähigkeitsprüfung des Ziels (`_meta.steering.supported`) bleibt, der Transport folgt der Quelle (opencode 2.3.2 lehnt einen zweiten `session/prompt` ab). Konfig-referenzierte Credential-Namen (Codex `env_key` usw.) unverändert übernehmen. Ziel-Test `tests/test_concile_phase_a.py:251` (`child_seat_env({...})`) anpassen, wie es `d5e4688` in der Quelle tut. |
| **1Hb** Raumzugriff, Redaction-Keys (`3a0a807`, `3437408`) | nichts | `event_log_rooms.py`(1), `orchestrator_turns.py`(3), `server_dispatch.py`(4) | **portieren** (mit 1G) | Fallback `read-only` für unbekannte `default_access_mode` (`event_log_rooms.py:78`) und keine Wiederauferstehung (`orchestrator_catalog.py:607`) setzen die eigene Ziel-Regel „fail closed“ durch. **Nicht** geändert werden die expliziten Defaults (`turbo`/`full-access` bei neuen Seats, `create_room`-Parameter); das ist eine Produktentscheidung (§6). |
| **1.R** Release 1.0.2 (`cd30c08`, `7d8d390`) | Version 1.1.0, `bump_version.py` | Konflikte in allen Versionsstellen | **entfällt** (Versionsteil), **anpassen** (Doku) | Kein manuelles Bumpen. Security-Abschnitt aus `CHANGELOG.md`/`SECURITY.md` inhaltlich übernehmen. Nächste Version per `scripts/bump_version.py`: Zwischenrelease **1.1.1** (nur Welle 0/1, kein Schema), Zielversion des Plans **1.2.0** statt 1.1.0. |
| **G-arch** (`1d95322` Doku) | — | — | **entfällt** | Plan-Dokumente ziehen mit Schritt DOC um. |
| **2A** Migrationsrunner (`46faab2`, unmerged) | nichts | `db_schema.py`(1), `concile_server.py`(1) | **anpassen** | Migration 001 als „Baseline v1.1.0“: Sie muss v1.0.0-, v1.0.1- und v1.1.0-DBs idempotent auf denselben Stand bringen, inkl. `rooms.auto_mode`, `auto_max_rounds`, `auto_compact` (in `CREATE TABLE rooms` aufnehmen, nicht nur ALTER). Neue Fixture `tests/fixtures/db_v1_1_0.sql`, erzeugt mit echtem Zielcode. Der Runner-Aufruf wandert in die umgebaute Owner-/Worker-Startsequenz von `concile_server.py`. Der Spalten-Default `read-only` per Tabellen-Neuaufbau bleibt (nur Fallback); explizite Create-Defaults bleiben Produktentscheidung. Upgrade-Test gegen eine **Kopie** einer echten v1.1.0-DB. |

---

## 4. Plan-Deltas Wellen 2–5, neue Befunde, Regelkonflikte

### 4.1 Wellen 2–5

| Task | Delta durch das Ziel | Konkrete Planänderung |
|---|---|---|
| §1 Zielversion | Ziel ist bereits 1.1.0 | Zielversion **1.2.0**, Zwischenrelease **1.1.1**; Branches `refactor/v1.2-<task>` von `refactor/v1.2` |
| G-perf | andere Codelinie | Baseline auf `9a424f2` neu erfassen; Szenario „Autopilot 2 Seats, 2 Runden (Fake-Adapter)“ ergänzen |
| 2A | siehe §3 | Baseline 001 = v1.1.0; drei Fixtures (v1.0.0, v1.0.1, v1.1.0) |
| 2B Status-Enums | Persistierte Statusmengen für runs, goals, attempts, interactions, workflows und schedules sind im Ziel **unverändert** (Literal-Diff Basis vs. Ziel ohne neue DB-Werte; `ledger_common.py`, `cron_expr.py` byte-identisch). Neu nur im Speicher: Autopilot-Signale `continue, discuss, handoff, done, need_human` plus abgeleitet `cancelled, timeout, usage_limit, error` (`autopilot.py:48-72`, `233-241`); Stop-Gründe `auto_off, no_targets, seat_error, superseded, user_stop`; Reason-Codes `auto_off, max_rounds, need_human, quorum_consensus, quorum_done, seat_error, seat_timeout, stagnation, usage_limit, user_stop, waiting_inflight` | (a) Anhang B.3 um **Schedules** ergänzen (`VALID_SCHEDULE_STATUSES` `cron_expr.py:15-26`, `needs_reconcile` jetzt Quarantäne-Ziel `scheduler.py:628`), mit `CHECK` in Migration 002 oder 003. (b) Autopilot-Signal, Stop-Grund und Reason-Code als `str`-Enums ohne DB-`CHECK` (sie stehen nur in Event-Metadaten). (c) `update_run_seat(only_if_status=…)` als Transition-Guard in `ALLOWED_TRANSITIONS` abbilden. |
| 2C Scheduler | Poison-Row-Isolation und Quarantäne existieren (`scheduler.py:540-640`) | Bestehendes übernehmen; offen bleiben `tz`, Claim-Spalten, `schedule_runs`, Owner-Lease statt `_pid_alive` (`scheduler.py:564`) |
| 2D DB-Wartung | CLI umgebaut (`--status/--drain/--undrain/--shutdown`, `concile_server.py:585-690`) | `--backup`/`--maintenance` in den neuen Parser; Worker-Owner-Lock wie in 2A |
| 3A Registry | 8 Provider-IDs, Transportvarianten (§1.3), neue Fähigkeiten | `Capabilities` erweitern um `mid_turn_steering`, `steer_via_prompt` (agy ≥ 1.5), `native_compact` (ersetzt `AUTO_COMPACT_NATIVE_PROVIDERS`), `read_only_enforced`/`blocks_file_writes` (Voraussetzung für `/btw`-Sidecar), `fork_session` (`/btw`-Fork), `background_activity` (agy `has_running_tasks`), `timeout_policy` (aus `ProgressDeadline`, dafür neu `providers/timeouts.py`). `antigravity` als **ein** Treiber mit Transport-Option `stream-json`/`acp`; die Provider-ID `acp` wird eine ACP-Instanz (`flavor=agy`), dazu Seat-Migration. Instanz-Config übernimmt `hermes_provider` und Lean-Profil-Pfad. `_PROVIDER_MIN_VERSIONS` aus dem Ziel (`slash_commands.py:99-106`) in `compat.json`. |
| 3C JsonRpcConnection | `concile/jsonrpc.py` existiert (nur Envelope-Helfer und Codes, Server-Seite) | Transport baut auf `jsonrpc.py` auf (Codes, `ok/err`, `is_*`); Modulname `concile/providers/transport/rpc_connection.py`, um die Namenskollision mit `concile/jsonrpc.py` zu vermeiden |
| 3D–3G | AGY hat zwei Transporte und einen eigenen ACP-Pool; Pi und AGY Warm-Pools je 16 | 3F übernimmt den eingebetteten AGY-`AcpClient` (Flavor `agy` inkl. Prompt-Steering und Lean-Profil). 3G: AGY-stream-json nur noch Fallback, der Prompt geht per stdin |
| 3J SessionPool | 5 Pools (Codex geteilt, Pi 16, AGY-Prozesse 16, AGY-ACP 16, ACP-Adapter FIFO × 3) | Globales Budget über alle fünf; Pool-Größen konfigurierbar (P3.3) |
| 4A Coalescer / `seat_items` | Partial-Checkpoint-Events (`event_log_runs.py:225-268`), `seat_states_json` mit `partial_event_id`/`checkpoint_seq` | `seat_items` um `partial_event_id`, `checkpoint_seq` erweitern; Checkpoint bei Fehler bleibt sofort (nicht erst nach Peer-Join) |
| 4B Effects (Anhang C) | Rolling Waves: jede Welle hat eigene `run_id`, Seats starten Runde n+1, während andere noch Runde n laufen | C.3 umschreiben: Nutzernachricht → **Autopilot-Session** → Wellen (je Welle ein Run). Die Claim-Regel pro `(room, seat)` passt bereits; die raumweite Barriere (`room.delete`) muss alle Wellen **und** den Koordinator-Effect abdecken (neuer Kind `room.autopilot`, `process_bound = 1`). C.5 wie in §3 1D. |
| 4C `send_message` zerlegen | 3 899 LOC, Rekursion über `_inline_execute`, Detach über `_rolling_detach` | Zerlegung in `plan_round` → `AutopilotCoordinator` (Zustandsmaschine aus `orchestrator_turns.py:2959-3200` und `evaluate_autopilot_round`) → `WaveRunner` → `SeatTurn`; Rekursion durch eine explizite Schleife im Koordinator ersetzen. Live-Steer und `/btw` werden eigene Pre-Dispatch-Pfade in `TurnPlan`. Charakterisierungs-Goldens (0D) **vorher** um Autopilot- und Wellen-Szenarien erweitern. |
| 4D Mixins → Services | neuer geteilter Zustand (`_autopilot_sessions`, `_active_seats`, `_coord_pool`) | `AutopilotService` als eigener Service; Facade-Budget-Test durch Funktionsbudget ersetzen und den Invariant-Text in `SKILL.md` §2.2 mitziehen |
| 4E Dispatch-API | Schema-Quelle `mcp_protocol.TOOLS` (`additionalProperties: false`) | `dispatch_models.py` aus `mcp_protocol` ableiten (eine Quelle), Validator am Eingang; `concile_server.py` hat kein Schema mehr |
| 4F Slash-Registry | `/btw`, `/goal` haben Sonderpfade in `send_message` (`orchestrator_turns.py:375`, `894`) | Handler-Registry muss diese Pre-Dispatch-Varianten abbilden |
| 5A Suche | Housekeeping-Notes (`_is_housekeeping_system_note`) | Im FTS-Index markieren oder filtern |
| 5C i18n + Version | Version erledigt (§1.5); TS-Parität beim Build | Nur „eine Quelle pro Ebene“ und Inline-Labels bleiben übrig |
| 5D Retry/Backoff | Autopilot erkennt Usage-Limits per Regex (`autopilot.py:74-80`) | Auf `ProviderFailure.cls == usage_limit` umstellen, Regex entfernen |
| 5E UI | Autopilot-, Live-Zone- und Provider-Panel-Ausbau, E2E-UI-Tests | Store-Umbau muss Autopilot-Zustände und Rolling-Wave-Anzeige einschließen |

### 4.2 Neue Befunde im Ziel-Code

| ID | Schwere | Befund (Evidenz) | Auswirkung | Korrektur / Task |
|---|---|---|---|---|
| T-1 | **P1** | Wellen und Koordinator überdauern `send_message`: Seat-Futures auf `_pool` (`orchestrator_turns.py:2839-2957`), Koordinator-Loop auf `_coord_pool` (`:4121`); `close()` schließt Adapter vor dem Pool-Shutdown, `shutdown(wait=False)` ohne `cancel_futures` (`orchestrator.py:323-335`) | Eingereihte Wellen können nach dem Adapter-Close starten; Runs bleiben `running` bis zum Reaping (Inferenz) | 1D angepasst (§3) |
| T-2 | **P0** (Verschärfung P0-3) | `delete_room` berücksichtigt keine Autopilot-Sessions oder Wellen (`server_dispatch.py:226-242`); Auto-Live-Steer kehrt vor der Run-Registrierung zurück (`orchestrator_turns.py:451-512`) | Schreibzugriffe in einen gelöschten Raum durch spät startende Wellen (Inferenz) | 1G angepasst (§3) |
| T-3 | **P1** | Log-Redaction unvollständig: `_RedactingFilter` redigiert nur `getMessage()`, der Traceback wird später unredigiert formatiert (`log.py:49-62`); zusätzlich die P0-1-Lücken in `redact_text` | Secrets aus Exception-Texten landen in `run/worker.log` | 0B/`log.py`-Merge + 1A |
| T-4 | **P2** | `CONCILE_LOG_FILE` über `logging.FileHandler` ohne 0600 und ohne Symlink-Abweisung (`log.py:82`); `run/worker.log` ohne Rotation (`worker.py:1046-1058`) | Lesbare und unbegrenzt wachsende Logs (Inferenz: Umask-abhängig) | 0B-Merge (privater Rotating-Handler) |
| T-5 | **P1** | 152 stille Swallows, 30 davon in `orchestrator_turns.py`, darunter Autopilot-Pfade (`:2982`, `3038`, `3055`, `3106`, `3108`, `3132`) | verstößt gegen `AGENTS.md` („Never swallow exceptions silently“); Autopilot-Fehldiagnosen | Sweep SW |
| T-6 | **P2** | Eine Autopilot-Session belegt einen `_coord_pool`-Worker (max. 16, `orchestrator.py:135`) für die ganze Session (bis 50 Runden, `autopilot.py:21`) | Ab 16 gleichzeitigen Autopilot-Räumen werden neue Sends nur eingereiht (Inferenz) | Kapazität konfigurierbar (P3.3); strukturell in 4C (Koordinator als Effect/Zustandsmaschine statt blockierendem Thread) |
| T-7 | **P2** | God-Functions gewachsen (§1.2), `evaluate_autopilot_round` 583 LOC, rekursives `send_message` | nicht isoliert testbar; Goodhart des Facade-Tests | 4C |
| T-8 | **P2** | Neue Provider-Tabellen und -Ketten (`autopilot.py:25`, `orchestrator_turns.py:467-477`, `orchestrator.py:187`) | Provider-Logik in 26 Dateien verstreut | 3A/3B (G-arch-Allowlist) |
| T-9 | **P3** | Autopilot-Steuertags werden überall im Modelltext gesucht (`matches[-1]`, `autopilot.py:244-262`), nicht nur am Ende; Heuristik-Regexe DE/EN-spezifisch (`autopilot.py:88-118`, `286`) | Zitierter Workspace-Inhalt kann Stop oder Handoff auslösen (nur Loop-Steuerung, keine Rechteausweitung; Inferenz) | Nur `_TRAILING_STATUS_TAG_RE` werten (existiert bereits, `autopilot.py:39`); Heuristik-Texte in i18n |
| T-10 | **P3** | Schichtverletzungen: `ProgressDeadline` in `redaction.py:126-218`; `VALID_AUTO_MODES` doppelt (`db_schema.py:64`, `autopilot.py:18`) | Kopplung, Drift-Risiko | 3A (`providers/timeouts.py`), 2B (Enum in `db_schema`) |
| T-11 | **P2** | Prozessbudget: vier 16er-Pools plus ACP (§4.1 3J) | Speicher- und Prozessdruck (Inferenz) | 3J |
| T-12 | **P1** | `katex 0.16.47` im Ziel; die Quelle hat wegen GHSA-238p-pmpm-9mq7 auf 0.19.1 aktualisiert (`f76e293`) | Bekannte Schwachstelle im UI-Bundle (Betroffenheit von 0.16.47 beim Port per `npm audit` bestätigen) | 0A |
| T-13 | **P3** | Ruff-Gate am Tip rot (`tests/test_mcp_protocol.py:109`, RUF100 `D401`) | „Done“-Kriterium verletzt (WIP-Snapshot) | Port-Schritt DOC/0A |
| T-14 | **P3** | Doppelte F-Nummernräume: F01–F33 (Adapter, `tests/test_adapter_hardening.py:1`) und F01–F39 (Persistenz, `tests/test_persistence_hardening.py:1`) | Mehrdeutige Referenzen (z. B. F01, F07, F08 doppelt belegt) | Präfixe `FA-`/`FP-` und Zuordnung zu P-IDs in diesem Dokument fortführen |

Zuordnung der F-Befunde zu P-IDs (Evidenz: Testabschnitte): FA-F01 ↔ P1-5 (Teil), FA-F04 ↔ P1-5 (Pi), FA-F06 ↔ P1-2 (Codex-Reader), FA-F07 ↔ P2-10 (argv), FA-F33 ↔ neu (Resume-ID-Validierung, in der Quelle nicht vorhanden; behalten), FP-F03 ↔ P1-2/P2-7 (Scheduler), FP-F08 ↔ P0-5 (Teil), FP-F10 ↔ P1-6 (Flusher-Join), FP-F19 ↔ P2-8 (Assert), FP-F30 ↔ fail-closed bei unbekanntem Provider (neu, behalten).

### 4.3 Konflikte mit Ziel-`AGENTS.md` / `concile-dev`-SKILL

| # | Regel im Ziel | Plan-/Quell-Entscheidung | Empfehlung |
|---|---|---|---|
| K-1 | Logging „writes to stderr“, `CONCILE_LOG_FILE` optional (`AGENTS.md`, `SKILL.md` §2.5); Worker-Logs in `~/.concile/run/worker.log` | 0B: Rotating-File `<data_dir>/logs/concile.log` nur für den Owner | stderr bleibt Default für alle Prozesse (Proxy-stdout geschützt). Der Owner (Worker/Standalone/HTTP) installiert **zusätzlich** den privaten Rotating-Handler. `run/worker.log` bleibt Auffangbecken für rohe stderr-Ausgabe (Crashes) und wird beim Spawn rotiert. Den SKILL-Satz zu Worker-Logs auf beide Pfade aktualisieren. |
| K-2 | `CONCILE_LOG_LEVEL` Default `WARNING` (`log.py:73`) | Default `INFO` | stderr `WARNING`, Owner-Datei `INFO`; Swallow-Sweep auf `debug` mit `exc_info` |
| K-3 | Version nur über `scripts/bump_version.py` | 1.R: manueller Bump auf 1.0.2 an ~10 Stellen | Script verwenden; 1.1.1 (Zwischenrelease), 1.2.0 (Ziel) |
| K-4 | „Done“: `uvx ruff check` grün, `compileall` 3.9, `npm --prefix ui run check`, volle pytest-Suite | G-lint als Baseline-Ratchet mit anderem Regelset; zusätzliche Gates G-perf/G-sec/G-replay/G-arch | Ziel-„Done“ als Pflichtmenge, unsere Gates als Obermenge. Unter Ziel-Ruff erzeugen **unsere neuen Dateien 96 Fehler** (92 RUF100 für `noqa: E402/BLE001/E731`, 4 EXE001; Evidenz: Ruff auf Archiv-Kopie). Beim Port `ruff check --fix` (RUF100) und Exec-Bits auf `scripts/*.py` setzen. Nach SW `BLE001,S110,S112` in `select` aufnehmen. |
| K-5 | Nach Änderungen an `ui/src` das Bundle bauen und committen; Bundle-Sync-Test byte-genau | Plan §2.3: Nur der Koordinator baut `ui/dist` | Agenten-Branches bauen und committen `ui/dist` (Branch bleibt grün). Bei Merge-Konflikten in `ui/dist/concile.html` löst der Koordinator nie von Hand auf, sondern baut neu (`npm --prefix ui run build`). |
| K-6 | „New provider: register in `orchestrator.py` and `_adapter_for`“ | Welle 3: Registry | SKILL-Rezept in 3B ersetzen |
| K-7 | Invariante: azyklischer Modulgraph **und Facade-Budgets** (Stage-3-Test) | 4D ersetzt Facade-Budgets durch ein Funktionsbudget | Bis 4D einhalten (1D-Logik in `orchestrator_lifecycle.py`); in 4D Test und SKILL gemeinsam ändern |
| K-8 | Git-Hooks laufen bewusst (`git_utils.py:15-18`) | P0-5: Hooks aus | Entscheidung Nutzer (§6); Empfehlung: aus (fail closed), Ausnahme nur per explizitem Opt-in pro Workspace |
| K-9 | „Fail closed: never … fall back to a more permissive access mode“ | 1G/1Hb setzen das um; das Ziel verletzt es (`event_log_rooms.py:78`) | 1G/1Hb portieren; explizite Turbo/Full-Access-Defaults als dokumentierte Produktentscheidung belassen |
| K-10 | Rezept „`child_seat_env()`“ ohne Argumente | 1D/1Ha: `child_seat_env(driver, overlay)` | SKILL-Rezept mit dem Port aktualisieren |
| K-11 | „Never hand-build JSON-RPC envelopes; use `jsonrpc.ok/err`“ (MCP-Oberfläche) | 1F baut ACP-Antworten (Client-Seite) von Hand | Für Antworten `jsonrpc.ok/err` nutzen; Request-Seite in 3C zentralisieren |
| K-12 | Testaufruf `uv run --python 3.9 --no-project --with pytest` | G-test: `uv run --with pytest` + `tool.uv.managed=false` | Gate-Befehle auf die Ziel-Variante umstellen; `tool.uv.managed` entfällt (das Ziel hat `[dependency-groups]`) |
| K-13 | `pytest`: `filterwarnings = error::PytestUnhandledThreadExceptionWarning`, `--strict-markers` | Replay-/Bench-Tests starten Threads | Beim Port prüfen; Thread-Exceptions in `tests/replay/gates.py` sauber joinen (Inferenz: Risiko, nicht beobachtet) |

---

## 5. Empfohlene Port-Reihenfolge (Wellen 0+1 → `refactor/v1.2`)

**Mechanik (Evidenz §0.1):** In einem Worktree des Ziel-Repos, Branch `refactor/v1.2-<task>` von `refactor/v1.2`:
`git fetch /Users/jan/gh/concilev1.0.1 refactor/v1.1-<task> refactor/v1.1` → `git cherry-pick -x <commits>`. Die Merge-Basis ist der Quell-Elterncommit (Code-Tree ≡ v1.0.1); Konfliktzahlen und Hunks stehen in §3. Merge nach `refactor/v1.2` mit `--no-ff`, ein Task pro Merge. Kein Push, kein Eingriff in `/Users/jan/gh/concile` (Main-Checkout mit uncommitteten Nutzeränderungen).

**Gates je Schritt (G-port):**
- `uvx ruff check concile concile_server.py tests scripts plugins`
- `/usr/bin/python3 -m compileall -q concile concile_server.py plugins scripts`
- `npm --prefix ui run check` (bei UI-Änderungen)
- `uv run --python 3.9 --no-project --with pytest pytest tests -q`
- dazu G-sec/G-replay (ab 0D/1A) und G-perf (ab 0C)

**Rollback je Schritt:** `git revert -m 1 <merge>` auf `refactor/v1.2`. Welle 0/1 ändert kein Schema, also ist kein DB-Rollback nötig. Für 2A: Backup aus `<data_dir>/backups/` zurückspielen.

- [ ] **DOC [K]** Plan-Dokumente nach `docs/` des Ziels kopieren (Assessment, Plan, Muster, dieses Delta), dazu `scripts/check_plan_ownership.py` (Pfad `PLAN` auf das Delta-Dokument oder einen Parameter umstellen). Ruff-Tip-Fehler `tests/test_mcp_protocol.py:109` beheben. *Validierung:* G-port grün auf dem Tip. *Rollback:* Revert.
- [ ] **L [K]** `log.py`-Merge (Regel §3 0B): `concile/log.py`, `concile/worker.py` (Zähler in `worker/status`), `concile_server.py` (Owner-Setup), `tests/test_concile_logging.py` (an die Ziel-API angepasst; Fixture `capture_concile_log` bleibt). *Validierung:* Fault-Injection-Tests (Codex-Reader, Scheduler-Tick, Heartbeat), Redaction-Test mit Secret im Traceback. *Rollback:* Revert.
- [ ] **Gruppe port1 [A, parallel]** 0A, 0C, 0D, 1A, 1B, 1C (disjunkt, siehe Block). 0C/0D: Baseline und Goldens neu auf dem Ziel erzeugen. Merge-Reihenfolge 1A → 1B → 1C → 0A → 0C → 0D. 0D zuletzt, damit die Goldens den Stand nach 1C sehen; 1A/1B/1C ändern `send_message` nicht.
- [ ] **Gruppe port2 [A, parallel]** 1D (mit `orchestrator_lifecycle.py`), 1E, 1G (+1Hb). Merge-Reihenfolge 1G → 1D → 1E. *Validierung zusätzlich:* Replay „delete_room während Rolling Wave“ (neu), „close() während Autopilot“ (neu), Pi „Steer während Compaction“, Live-Steer auf `pi`.
- [ ] **port3 [K, seriell]** 1F: inkl. Durchreichen des Continuation-Handlers durch `AgyAdapter` (Datei `agy_adapter.py`, deshalb nach port2). *Validierung:* Replays hermes_acp/agy_acp/opencode, neues Szenario „agy native ACP: Hintergrundprozess endet nach Settlement“, Steering-Prompt während des Turns öffnet keine Fortsetzung.
- [ ] **port4 [K, seriell]** 1Ha: Env überall, ACP-Wiring, opencode-Steering. *Validierung:* `tests/test_concile_env_config_refs.py`, `scripts/live_restart_*.py` gegen installierte CLIs (Koordinator).
- [ ] **port5 [K, seriell]** SW: Swallow-Sweep neu auf dem Zielcode über alle `concile/*.py` und `concile_server.py`. *DoD:* AST-Zählung stiller Swallows = 0; danach `BLE001,S110,S112` in Ruff-`select`, `lint_gate.py` entfernen oder als Ratchet behalten. *Validierung:* G-perf (Debug-Logging aus).
- [ ] **port6 [K]** REL: `ui/dist` neu bauen, `CHANGELOG.md`/`SECURITY.md` (Security-Abschnitt aus `cd30c08`/`7d8d390`, Befund-IDs ohne Exploit-Details), `python3 scripts/bump_version.py 1.1.1`, volle Gates, Upgrade-Test mit **Kopie** einer echten DB. Tag und Push nur nach Freigabe.
- [ ] **port7 [K]** 2A angepasst (§3); danach weiter mit Plan-Welle 2 auf `refactor/v1.2`.

```ownership
port0: DOC docs/REFACTORING_ASSESSMENT_2026-12.md+ docs/REFACTORING_PLAN_v1.1.md+ docs/T3CODE_PROVIDER_PATTERNS.md+ docs/REFACTORING_DELTA_sota-1.2.md+ scripts/check_plan_ownership.py+ tests/test_mcp_protocol.py
port0b: L concile/log.py concile/worker.py concile_server.py tests/test_concile_logging.py+
port1: 0A pyproject.toml .github/workflows/ci.yml scripts/lint_gate.py+ .ruff-baseline.json+ ui/package.json ui/package-lock.json ui/tsconfig.json ui/budget.json ui/build.mjs tests/test_concile_perf.py ui/dist/concile.html
port1: 0C scripts/bench.py+ scripts/arch_report.py+ tests/test_concile_bench.py+ tests/bench_baseline.json+
port1: 0D tests/replay/+ scripts/record_replay.py+ tests/test_concile_characterization.py+ tests/test_concile_replay.py+ tests/test_concile_replay_recorded.py+
port1: 1A concile/redaction.py tests/test_concile_redaction_corpus.py+
port1: 1B concile/git_utils.py concile/worktree_manager.py concile/workspace_evidence.py tests/test_concile_git_hardening.py+ tests/test_persistence_hardening.py
port1: 1C concile/http_transport.py ui/src/banners.ts ui/src/i18n.ts tests/test_concile_http_headers.py+ tests/test_concile_patch_preview.py+
port2: 1D concile/proc_utils.py concile/agy_adapter.py concile/claude_adapter.py concile/hermes_adapter.py concile/orchestrator.py concile/orchestrator_lifecycle.py+ tests/test_concile_proc_lifecycle.py+ tests/test_adapter_hardening.py
port2: 1E concile/pi_adapter.py tests/replay/fixtures/pi/ tests/test_concile_pi_settlement.py+ tests/test_concile_replay.py
port2: 1G concile/server_dispatch.py concile/orchestrator_cancel.py concile/orchestrator_catalog.py concile/orchestrator_turns.py concile/event_log_rooms.py concile/db_schema.py concile/i18n.py concile/redaction.py concile_server.py tests/test_concile_room_delete.py+ tests/test_concile_room_access.py+ tests/test_concile_worker.py tests/test_concile_redaction_corpus.py
port3: 1F concile/acp_adapter.py concile/orchestrator_interactions.py concile/agy_adapter.py tests/replay/fixtures/hermes_acp/ tests/replay/fixtures/agy_acp/ tests/replay/fixtures/opencode/ tests/test_concile_acp_continuation.py+ tests/test_concile_replay.py
port4: 1Ha concile/proc_utils.py concile/acp_adapter.py concile/codex_adapter.py concile/pi_adapter.py concile/orchestrator.py tests/test_concile_acp.py tests/test_concile_env_config_refs.py+ tests/test_concile_phase_a.py tests/test_concile_proc_lifecycle.py tests/test_concile_acp_continuation.py tests/test_concile_workflow_eval.py tests/replay/fixtures/
port5: SW concile/*.py(except-sweep) concile_server.py pyproject.toml
port6: REL ui/dist/concile.html CHANGELOG.md SECURITY.md concile/__init__.py plugins/ ui/package.json ui/package-lock.json
port7: 2A concile/db_schema.py concile/event_log.py concile/event_log_runs.py concile/workflows.py concile_server.py docs/INSTALLATION.md tests/fixtures/+ tests/test_concile_migrations.py+ tests/test_concile_ledger_drift.py tests/test_concile_server.py tests/test_concile_workflows.py
```

Hinweise zum Block:
- In `port1` und `port2` ist jede Datei genau einem Task zugeordnet. `tests/test_concile_replay.py` gehört in `port1` 0D und in `port2` 1E, also in verschiedenen Gruppen. 1F (`port3`) teilt `tests/test_concile_replay.py` mit 1E und `agy_adapter.py` mit 1D und läuft deshalb seriell danach.
- `concile/redaction.py` gehört in `port1` 1A und in `port2` 1G (Redaction-Teil von `3a0a807`), also ebenfalls in verschiedenen Gruppen.
- 1E darf `tests/test_adapter_hardening.py` (Pi-Tests F04/F05) nicht ändern. Wird dort eine Anpassung nötig, stoppt der Agent und meldet; der Koordinator ändert die Datei nach dem Merge von 1D.

---

## 6. Offene Entscheidungen für den Nutzer

| # | Frage | Optionen | Empfehlung |
|---|---|---|---|
| E-1 | Git-Hooks bei Worktree-Operationen (K-8) | aus (Quelle) / an (Ziel) / Opt-in pro Workspace | aus + Opt-in |
| E-2 | Default-Zugriffsmodi neuer Seats (`turbo`/`full-access`, `db_schema.py:80-110`) | beibehalten / auf `read-only` zurück | beibehalten (Produktentscheidung im Ziel), aber Fallback für unbekannte oder alte Werte `read-only` (1G/1Hb) |
| E-3 | Zwischenrelease nach Welle 0/1 | 1.1.1 / keines | 1.1.1 (Security-Port ohne Schema) |
| E-4 | Logging-Senke (K-1) | nur stderr / stderr + Owner-Rotating-File | stderr + Owner-Rotating-File |
| E-5 | Provider-ID `acp` vs. `antigravity`-ACP-Transport (§1.3) | beide behalten / `acp` in 3A in eine ACP-Instanz migrieren | migrieren (eine Quelle der Wahrheit) |

### 6.1 Entscheidungen (2026-12-06)

| # | Entscheidung |
|---|---|
| E-1 | Git-Hooks bei Concile-internen Git-Operationen **aus**, pro Workspace per explizitem Opt-in wieder einschaltbar. |
| E-2 | Neue Seats behalten `turbo`/`full-access` (Produktentscheidung der sota-Linie); unbekannte oder alte gespeicherte Werte fallen auf `read-only` zurück. |
| E-3 | Zwischenrelease **1.1.1** nach dem Port von Welle 0+1 (über `scripts/bump_version.py`); Merge nach `main`, Tag und Push nur nach Freigabe. Zielversion des Plans **1.2.0**. |
| E-3b | *Korrektur 2026-12-06:* Seit dem Tag `v1.1.0` enthält `[Unreleased]` neue Features (Rolling Autopilot, natives AGY-ACP, Live-Steer, `/btw`-Sidecar u. a.). Release-Kandidat daher **1.2.0** (Minor nach SemVer); Zielversion der Plan-Wellen 2–5 wird **1.3.0**. |
| E-4 | Logging: stderr bleibt Default für alle Prozesse; der Owner-Prozess installiert zusätzlich den privaten Rotating-File-Handler (Empfehlung übernommen). |
| E-5 | Provider-ID `acp` wird in 3A in eine ACP-Instanz (`flavor=agy`) migriert (Empfehlung übernommen). |
| E-6 | *2026-12-07 (aus 4C-d):* Stopp mitten in einer Welle — ein Seat, der trotz Stopp fertig antwortet, bleibt `completed` (Antwort wird behalten); die Stopp-Meldung trennt ehrlich zwischen „gestoppt“ und „hat trotz Stopp fertig geantwortet“. Kein neuer DB-Status. |
| E-7 | *2026-12-07 (aus 4C-d):* `auto_mode=off` mitten in einer Sitzung — beide Autopilot-Modi (synchron und rollend) werten die laufende Runde noch aus und zeigen ihre Abschluss-Notiz; `LoopPolicy.early_room_check` entfällt. |
