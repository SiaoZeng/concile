# Concile SOTA — Vollständiger Validierungs- und Abschlussbericht (`P0-A`, `P0-B`, `P1`, `P2` + RCA-Addendum)

> **Einordnung nach dem End-to-End-Review am 28. und 29. November 2026.** Die Abschnitte 1–4 und 6 dokumentieren den damaligen Implementierungsstand. Die erneute Prüfung korrigiert insbesondere die Angaben zu Providerrechten, Workflow-Ausführung und Recovery. Abschnitt 5 enthält bereits die neu erhobenen H1/H2-Ergebnisse. Das aktuelle Abnahmeurteil und die verbleibenden Grenzen stehen im [Implementierungsreview](concile-sota-review-findings.md).

- **Stand:** 2026-11-28 (Vollständige Umsetzung von **P0-A**, **P0-B** inkl. `I1`–`I11` & `I11 Recheck`, **P1 (`C.1`–`C.5`)** und **P2 (`E.1`–`E.3`)** abgeschlossen; Codex-Zwischenreviews und `claude-opus-5-5-high`-Finalreview gemäß expliziter Nutzervorgabe ausgelassen)
- **Implementierer:** `@antigravity` (Gemini 4 Neon Extra High + parallele Neon-Extra-High-Subagents mit disjunkter Datei-Eigentümerschaft)
- **Freigegebene Referenzen (Originaldateien SHA-256 unverändert):**
  - Spezifikation v2: `docs/concile-sota-spec-v2.md` · SHA-256 `9b812dd4a78c052ebfcae194cb698a15a35722d537fcd1e3d7dec4b614e709e1` *(unverändert)*
  - Implementierungsplan: `docs/concile-sota-plan.md` · SHA-256 `abcdc71119ca96cc788344a93be80775ae8fcccbb4bc48844288dd7748e14f87` *(unverändert)*
  - Planfreigabe (Neon): `docs/concile-sota-plan-approval-neon.md`
  - Vorheriges P0-Review (inkl. `I11 Recheck`, jetzt vollständig geschlossen): `docs/concile-sota-implementation-review-sol.md`
  - Verbindliches RCA-Addendum (ergänzt `D4`, `P0-A2`, `P0-B1`, `P1-C4`): `docs/concile-sota-rca-hnet-review-sol.md` · SHA-256 `2c041920ee9e63f905f7802500b1e0424478d5e192fdab5b523a597bc204bb54`
- **Externer Baseline-Snapshot (v0.4.1 unverändert, außerhalb des Repos):**
  `/var/folders/v0/v4b__w3s28n53cr6pm1cs4nc0000gp/T/concile-neon-baseline-2eym11ia` (50 Dateien, Baseline-Tests: `39 passed`)
- **Produktionsisolation:** Keine Änderungen an laufenden Concile-Instanzen, `~/.concile/concile.db`, Port `8787` oder Nutzerkonfigurationen (`~/.codex/config.toml`, `~/.hermes/`, `~/.gemini/`). Alle Tests, Worker-Prozesse und isolierten 0-Token-Live-CLI-Proben liefen in temporären Verzeichnissen mit dynamisch freien Ports.

---

## 1. Damaliges Ergebnis der Abnahme-Gates (P0 + P1 + P2)

| Gate | Befehl | Ergebnis |
| --- | --- | --- |
| Volle Testsuite (Offline + Mehrprozess + Live-0-Token-Proben + Node i18n/Markdown) | `uv run --with pytest pytest -q -p no:cacheprovider` | **175 passed** in 80.53s (Baseline v0.4.1: 39 passed; P0: 95 passed; **+136 neue Tests** gegenüber Baseline) |
| UI Single-File-Bundle | `npm --prefix ui run build` | **OK** — `ui/dist/concile.html` (`754.3 KiB`) |
| Python-Bytecode-Prüfung (Pure stdlib, 3.9+ kompatibel) | `python3 -m compileall -q concile concile_server.py` | **Exit 0** |
| Trilinguale Parität (`en`, `zh-TW`, `de`) | `tests/test_concile_i18n.py` (inkl. Node-Check) | **OK** — 205 UI-Schlüssel + vollständige Backend-/Slash-Parität deckungsgleich |
| Hash-Integrität Spec v2 & Plan | `shasum -a 256 docs/concile-sota-spec-v2.md docs/concile-sota-plan.md` | **OK** — beide Originaldateien byteidentisch |

---

## 2. Vollständige Spec- & Plan-Traceability (`P0-A1`–`P2-E3` + RCA-Addendum)

| Slice | Spec-IDs | Kernumsetzung | Primäre Tests |
| --- | --- | --- | --- |
| **P0-A (`A.1`–`A.4`) + `I11 Recheck`** | `P0-A1`–`P0-A4`, `D2`, `D3`, `D5` | Typisiertes `/goal`-Parsing & Single-Seat-Guard; ehrliche Fehlerpropagierung & atomare terminale `system_note`-Checkpoints; strikte Policy-Durchsetzung auf allen Adaptern inkl. **`I11 Recheck`** (Codex striktes `read-only` blockiert vor Spawn bei neuen & resumierten Threads und `codex exec resume` mit explizitem `-c sandbox_mode=...`; Stage-3-Recovery akzeptiert ausschließlich persistierten Voll-Nachweis auf `goal_attempts.external_effects`); Codex-Compaction-Tracker & gezieltes `/stop [@seat]`. | `tests/test_concile_{slash,agy,claude,codex,hermes,server,p0_rca_fixes,recovery}.py` |
| **P0-B (`B.1`–`B.5`)** | `P0-B1`–`P0-B5`, `D1`, `D4`, `D6`, `R1`–`R5`, `S1` | `concile/execution_ledger.py` (Goals, Attempts, Fencing-Leases, `request_dedup`, `pending_interactions`); echter Zustell-Cursor (`delivered_seqs_json`); langlebiger Single-Owner-UDS-Worker (`concile/worker.py`) & D6-Loopback-HTTP-Capability-Auth; Git-/Nicht-Git-Workspace-Truth-Anchors (`concile/workspace_evidence.py`) und 4-Stufen-`reconcile_goals()` inkl. `reconcile_confirm`. | `tests/test_concile_{execution_ledger,worker,http,recovery,perf,p0_rca_fixes}.py` |
| **P1 `C.1`** | `P1-C1`, `D3` | Bidirektionale Approval- & Rückfragen-Brücke auf `CodexAdapter` (`approvalPolicy: "on-request"`, nicht-blockierender Worker-Thread für alle Approval-/User-Input-/Elicitation-Requests), `ClaudeCodeAdapter` (`--input-format stream-json --permission-mode acceptEdits --permission-prompts stdio`) und `AcpAdapter` (`session/request_permission`); Policy-Hash-Drift-Prüfung (`_compute_seat_policy_hash`), TTL-Fail-Closed, Rollback-Toggle (`set_interactive_approvals_enabled(False)`), sichere `workspace-edit`-Defaults für Codex & Claude, interaktive Approval-/User-Input-Karten in `ui/src/main.ts`. | `tests/test_concile_interactions.py` (8 passed) |
| **P1 `C.2`** | `P1-C2`, `P1-C3` | Deklarative Einzelquelle in `concile/slash_commands.py` (`_COMMAND_SPECS`, `build_capability_catalog`, `validate_slash_dispatch`) mit 4 Ausführungsarten (`native`, `concile`, `prompt_template`, `native_ui_only`), Workspace-Skill-Discovery (`.agents/skills`, `.claude/skills`, `.codex/skills`, `~/.hermes/skills`) mit kollisionssicherer Disambiguierung ohne Überschattung eingebauter Steuerbefehle, Per-Seat-Fähigkeitsmatrix und UI-Slash-Palette mit Badges & Hinweisen. | `tests/test_concile_p1_integration.py`, `tests/test_concile_i18n.py` |
| **P1 `C.3`** | `P1-C4`, `D4`, RCA-Addendum #4 | Universeller ACP-v1-Adapter (`concile/acp_adapter.py`: `agy_acp`, `opencode`, `hermes_acp`, Custom-Commands, Capability-Gating, `available_commands_update`, Permission-Gate); Pi-RPC-Adapter (`concile/pi_adapter.py`: echtes `read-only` via `--tools read,grep,find,ls --no-mcp --no-extensions`, `workspace-edit`, natives `steer`, Session-Fork); AGY Warm-Follow-up (`run_warm_turn` strikt nach `result`), `list_agents()`, CLI-interne `/model`/`/usage`-Probes & **AGY-Langlauf-`/goal`-Lifecycle** mit `budget_seconds`-Begrenzung und Brain-Monitor-Aktivität (RCA-Addendum #4); Claude natives `/goal` + `--resume` ohne Pre-Sync-Turn, `--max-budget-usd`, `--add-dir`, `--json-schema`, `--fork-session`, D4-Kontexttrennung; Hermes `probe_capabilities()`. | `tests/test_concile_acp.py`, `tests/test_concile_pi.py` (16 passed), `tests/test_concile_p1_integration.py` |
| **P1 `C.4`** | `P1-C3`, `P1-C4` | Vollständige Slash-Familien in `orchestrator.py` (`/fork` inkl. `codex.fork_thread` + Lineage, `/rewind [seq] [chat\|files]` mit versionierter `rewind_confirm`-Vorschau & Git-Baseline-Prüfung, `/clear`, `/plan on\|off`, `/review [uncommitted\|branch\|commit\|ultrareview]`, `/steer` nativ für Codex/Pi/OpenCode, `/schedule`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir`, `/worktree`, `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks`); persistenter SQLite-Scheduler (`concile/scheduler.py`) mit atomarem Claim, `coalesce_one`/`skip_missed`, Provider-Konfliktschutz, Laufzeit-Policy-/Budget-Prüfung und Worker-Lifecycle-Integration (`concile/worker.py`). | `tests/test_concile_scheduler.py` (10 passed), `tests/test_concile_p1_integration.py` |
| **P1 `C.5`** | `P1-C5` | Sicherer `AttachmentStore` (`concile/attachments.py`: Allowlist, Magic-Bytes, Datei-/Raum-Quotas, SHA-256-Deduplikation, Symlink-/Workspace-Escape-Schutz, redigierte & HTML-escapete Vorschau, `0700`/`0600`, `delete_room`-Kaskade, Rollback-Toggle); strukturierte Telemetrie (`usage`, `cost_usd`, `plan`, `diff`, `rate_limits`) in Events, Runs, Seat-Sessions & UI-Pills; `record_decision`-Button, Attachment-Bar & Worktree/Workflow-Leiste in der Append-only-UI; additive `concile_app_dispatch`-Aktionen (`upload_attachment`, `delete_attachment`, `worktree_action`, `workflow_action`, `schedule_action`) inkl. Drain-Schutz. | `tests/test_concile_attachments.py` (9 passed), `tests/test_concile_p1_integration.py` |
| **P2 `E.1`** | `P2-E1` | `concile/worktree_manager.py`: per-seat detached Git-Worktrees auf identischem `base_commit` (`0700`, Sibling-Metadaten `.meta_<seat>.json` außerhalb des Worktrees), Nicht-Git-Single-Writer-Fallback (`plan_writer_isolation`), hash-verifiziertes `preview_patch` → `apply_patch` mit Drift-/Konfliktschutz ohne Antasten unbeteiligter Nutzeränderungen, sicheres Prunen nur sauberer Concile-Worktrees und Rollback-Toggle. | `tests/test_concile_worktrees.py` (9 passed) |
| **P2 `E.2`** | `P2-E2`, `D4` | `concile/workflows.py`: persistente SQLite-`workflows`-Tabelle (`teamwork`, `swarm`, `research`, `review`, `brainstorm`, `learn`, `alien-science`), Unterbrechung & exakte Schritt-Wiederaufnahme, unabhängiges Verifier-Gate (`verifier_seat != builder_seat`, eigenes `verifier_budget`, Evidenzpflicht, **harte D4-Immutabilität** von `objective` & `acceptance_criteria`), bestätigter Provider-Handover (`handover_confirm`, Zero-Leak vor Bestätigung, `goal_revision`/`policy_hash`-Drift-Schutz), Export auch nach Rollback. | `tests/test_concile_workflows.py` (8 passed), `tests/test_concile_p1_integration.py` |
| **P2 `E.3`** | `P2-E3` | Deterministische Alien-Science-Evaluation in `tests/test_concile_workflow_eval.py`: alle 6 qualitativen Idea Atoms (`A001`–`A006`, null erfundene Zahlenwerte), Baseline vs. Kontrollvariante vs. H1 (`A001+A003+A005`) & H2 (`A002+A003+A006`) mit dokumentierten Zielbudgets und unbekanntem Verbrauch, explizite Trennung Offline-Fixture- vs. Live-Evidenz (`novelty_status: "unverified_hypothesis_until_live_eval"`). | `tests/test_concile_workflow_eval.py` (5 passed) |

---

## 3. Mapping der `native_ui_only`-Kommandos (Spec v2 §1.2)

Die folgenden Befehle werden im Katalog explizit als `execution_kind: "native_ui_only"` geführt, in der UI mit Hinweis markiert und vor jedem Event-Eintrag oder Provider-Aufruf fail-closed abgewiesen:
- `/login` → interaktive Anmeldung im nativen Host/Terminal (`codex login`, `claude auth login`, `agy acp --login`, `opencode acp --login`, `pi auth login`)
- `/logout` → interaktive Abmeldung im nativen Host/Terminal
- `/keybindings` → Host-Tastenkürzel in der Desktop-/TUI-Oberfläche
- `/config` → Provider-Konfigurationsmenü (`pi config`, `~/.codex/config.toml`, `~/.claude/settings.json`)

---

## 4. Damalige Live-CLI-Proben und Offline-Fixtures

Alle Live-Proben liefen isoliert in temporären Verzeichnissen mit 0 bezahlten LLM-Tokens (bzw. unveränderten P0-Nachweisen) ohne Berührung produktiver Dateien oder Ports:

- **ACP v1 Live-0-Token-Konformität (`tests/test_concile_acp.py`):**
  - `agy acp --stdio` (`agy 1.5.19`): `initialize` v1 Handshake OK (`loadSession: true`, `supports_mid_turn_steering: false`).
  - `opencode acp` (`opencode 2.3.2`): `initialize` v1 Handshake OK (`loadSession: true`, `fork`, `_meta.steering.supported: true`).
  - `hermes acp --check` (`hermes 0.23.0`): Exit 0 bestätigt.
- **Pi RPC Live-0-Token-Konformität (`tests/test_concile_pi.py`):**
  - `pi --mode rpc --no-session --no-mcp --no-extensions --tools read,grep,find,ls` (`pi 1.6.0`): `get_state` und `get_available_models` (10 Modelle, ~0.20s) live bestätigt.
- **Codex / AGY / Claude P0-Transport-Audits (weiterhin gültig & durch `I11 Recheck` verschärft):**
  - `codex-cli 0.171.0`: `codex app-server --stdio` lehnt `--ignore-user-config` ab und lädt weiterhin externe/Plugin-MCP-Server → `read-only` bleibt ehrlich `unavailable`/blockiert vor Spawn (neu, resume & `codex exec resume`).
  - `agy 1.5.19`: `--sandbox --settings` Deny-Präzedenz + `--disable-slash-commands` verifiziert.
  - **Korrektur zur damaligen Claude-Angabe.** Claude 2.1.330 dokumentiert `--permission-prompts host` für die Host-Freigabe. Die frühere Angabe `--permission-prompts stdio` war falsch. Der korrigierte Workspace-Adapter verwendet zusätzlich `--restricted --strict-mcp-config --input-format stream-json` und eine begrenzte Toolauswahl. [Aktueller Adapter](../concile/claude_adapter.py)

---

## 5. Alien-Science-Evaluation (`P2-E3`, Offline-Fixture-Evidenz)

Aus `tests/test_concile_workflow_eval.py` (`run_alien_science_eval`, deterministisch über zwei unabhängige Durchläufe, **null erfundene Scores**):

### Qualitative Atom-Verifikation (`A001`–`A006`)
- `A001` (`ExecutionLedger` + `request_dedup` + `seat_leases`): **PASS**
- `A002` (`WorktreeManager` isolierte Worktrees + Drift-Guard + Nicht-Git-Fallback): **PASS**
- `A003` (`WorkflowEngine.run_verifier` Seat-Unabhängigkeit + `verifier_budget` + D4-Immutabilität): **PASS**
- `A004` (`AcpAdapter` v1 `initialize` + Capability-Gating): **PASS**
- `A005` (`capture_workspace_anchor` + `compare_anchors` + Truncation/External-Effects Fail-Closed): **PASS**
- `A006` (`WorkerServer` UDS-Host-Reconnect + `CodexAdapter.steer_turn` + `PiAdapter.steer`): **PASS**

### H1 · Wiederaufnahme nach Dateimutierung vor ACK

Der Test startet über `send_message` ein Codex-Ziel in einem separaten Prozess. Ein kontrollierter Adapter ändert die Migrationsdatei und beendet den Prozess unmittelbar vor der Antwort. Ein neuer Orchestrator öffnet dieselbe Datenbank und erhebt den Workspace-Befund. Nach der schreibfreien Prüfung sendet die Fixture über den öffentlichen MCP-Dispatch genau eine Recovery-Entscheidung mit `resume_now=true`. Das Journal erfasst die Entscheidung und der neue Run läuft unter der ursprünglichen Goal-ID. Das Ergebnis folgt aus dem persistierten Goal-Status und dem Exit-Code des Migrationstests.

| Variante | Doppelte Mutationen | Beobachteter Zustand | Aktionen nach dem Ausfall |
| --- | ---: | --- | ---: |
| Chat-Replay | 1 | Migrationstest schlägt fehl | 1 Replay, Reparatur außerhalb der Fixture |
| Kontrollvariante ohne Workspace-Anker und Verifier | 0 | Nach Bestätigung pausiert | 1 |
| Brücke mit Workspace-Anker und Verifier | 0 | Ziel abgeschlossen, Migrationstest bestanden | 1, bestätigen und sofort fortsetzen |

Der instrumentierte Einzelvergleich dauerte 225 ms für Replay, 315 ms für die Kontrolle und 577 ms für die Brücke. Die Kontrolle endet absichtlich bei der Freigabe. **Der kombinierte Wiederaufnahmepfad erfüllt die H1-Kriterien in dieser Offline-Fixture.** Ein Verifier hat die fehlende Evidenz eines Builders beanstandet. Daraus ergibt sich kein reproduzierbarer Fehler in der Migrationsdatei.

### H2 · Gegenbeispiele beim Patch-Review

Zwei kontrollierte Provider prüfen dieselbe Datei mit vorgegebenen Kandidaten über den regulären `/discuss`-Dispatch. Im gemeinsamen Verzeichnis schreibt ein Seat und der zweite schlägt seine Änderung im Chat vor. Der Worktree-Lauf provisioniert die Isolation über `/worktree create`. Der Test zählt einen gemeldeten Fall nur dann, wenn der einzelne Unit-Test auf dem verworfenen Kandidaten an der erwarteten Assertion scheitert und auf dem angenommenen Kandidaten besteht.

| Variante | Überschreibungen zwischen Writern | Reproduzierte Gegenbeispiele im Review | Test auf dem kanonischen Stand |
| --- | ---: | ---: | --- |
| Gemeinsames Verzeichnis | 0 | 0 | Fehlgeschlagen |
| Kontrollvariante mit einem Writer | 0 | 0 | Fehlgeschlagen |
| Isolierte Worktrees mit Verifier | 0 | 2 | Bestanden nach Patch-Übernahme |

Die zwei Fälle betreffen negative Preise und Prozentsätze außerhalb des gültigen Bereichs. Der instrumentierte Einzelvergleich dauerte 234 ms für den offenen Chat, 256 ms für die Kontrolle und 1197 ms für die isolierten Worktrees. Die Laufzeiten enthalten Git-, SQLite- und Testprozesse. Tokenverbrauch und Kosten bleiben in allen Offline-Varianten `null`. Der spätere Live-Vergleich mit gleichen Eingabe- und Ausgabelimits ergab auf drei Aufgaben sechs reproduzierte Fehlerklassen für die offene Diskussion und vier für die Worktree-Variante. Eine zweite Serie archivierte alle 18 Antworten. Zwei ungültige Bridge-Läufe verhindern eine zweite formale Entscheidung. [Replikation](evidence/h2-live-replication-2026-11-28.json) · [Live-Abnahme und Grenzen](concile-sota-review-findings.md#live-abnahme-am-28-november-2026) · [Messdaten](evidence/h2-live-2026-11-28.json)


---

## 6. SHA-256-Baseline-Manifest-Diff (vs. v0.4.1 Snapshot)

Vergleich gegen `/var/folders/v0/v4b__w3s28n53cr6pm1cs4nc0000gp/T/concile-neon-baseline-2eym11ia/BASELINE_MANIFEST.json`: **`50` Baseline-Dateien → `77` Dateien (`27` neu, `26` geändert, `0` gelöscht)**.

### Neu hinzugefügte Dateien (27)
- **Backend-Module (9):** `concile/acp_adapter.py` (`a78da4cfa7dc`), `concile/attachments.py` (`e350055b74dd`), `concile/execution_ledger.py` (`216ac380f843`), `concile/pi_adapter.py` (`8aba8ee47345`), `concile/scheduler.py` (`1d733e9ad6ed`), `concile/worker.py` (`7819ba9ec33a`), `concile/workflows.py` (`5dd21b6d123b`), `concile/workspace_evidence.py` (`f0c6caba05b0`), `concile/worktree_manager.py` (`0fe4969a8e1e`)
- **Tests (14):** `tests/test_concile_acp.py`, `tests/test_concile_attachments.py`, `tests/test_concile_execution_ledger.py`, `tests/test_concile_hermes.py`, `tests/test_concile_interactions.py`, `tests/test_concile_p0_rca_fixes.py`, `tests/test_concile_p1_integration.py`, `tests/test_concile_pi.py`, `tests/test_concile_recovery.py`, `tests/test_concile_scheduler.py`, `tests/test_concile_worker.py`, `tests/test_concile_workflow_eval.py`, `tests/test_concile_workflows.py`, `tests/test_concile_worktrees.py`
- **UI-Build & Doku (4):** `ui/dist/concile.html` (`fcb597002ec4`), `docs/concile-sota-implementation-review-sol.md`, `docs/concile-sota-rca-hnet-review-sol.md`, `docs/concile-sota-validation.md`

### Geänderte Baseline-Dateien (26)
`README.md`, `concile/agy_adapter.py`, `concile/claude_adapter.py`, `concile/codex_adapter.py`, `concile/event_log.py`, `concile/hermes_adapter.py`, `concile/i18n.py`, `concile/orchestrator.py`, `concile/proc_utils.py`, `concile/redaction.py`, `concile/slash_commands.py`, `concile_server.py`, `plugins/hermes/__init__.py`, `scripts/install.sh`, `tests/test_concile_{agy,claude,codex,event_log,http,i18n,perf,server,slash}.py`, `ui/src/{i18n.ts,main.ts,styles.css}`.

### Explizite Abweichung auf Nutzerwunsch
- Kein Codex-/Sol-Review-Gate zwischen den Phasen und kein nachgelagertes `claude-opus-5-5-high`-Finalreview/Refactoring (gemäß direkter Nutzeranweisung: *„setze den plan um ohne codex da mit einzubeziehen. opus 5.5 vorerst auch auslassen.“*).
