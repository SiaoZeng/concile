# Refactoring-Bedarfsbericht — Concile v1.0.1

- **Stand:** 2026-12-06, Commit `0e45d07` (`main`, clean)
- **Methode:** Statische Analyse (AST-Funktionslängen, Grep-Zählungen), gezieltes Lesen aller 41 Python- und 19 TS-Module in vier parallelen Review-Strängen (Control Plane, Persistenz/Scheduler, Provider-Adapter, Workspace/Security/UI), Stichproben-Verifikation der Kernbefunde, Testlauf.
- **Testlauf:** `uv run --with pytest pytest tests/ -q` → **339 passed, 4 skipped** (98,9 s). Übersprungen u. a. alle Node/esbuild-abhängigen UI-Tests, weil `ui/node_modules` fehlt.
- **Kennzeichnung:** *Evidenz* = im Code/Lauf verifiziert; *Inferenz* = abgeleitete Auswirkung, nicht reproduziert.

---

## 1. Gesamturteil

Concile ist **funktional reich und sicherheitsbewusst entworfen** (fail-closed Access-Modi, Fencing-Leases, CAS-Updates, saubere Loopback-Auth, O_NOFOLLOW-Attachments, XSS-sichere Markdown-Pipeline). Die v1.0.0-Modularisierung hat aber vor allem **Dateigrenzen** verschoben, nicht **Verantwortungsgrenzen**:

| Behauptung (ARCHITECTURE.md) | Realität (Evidenz) |
|---|---|
| „41 strikt azyklische Module“ | Import-DAG azyklisch, **Laufzeit-Kopplung zyklisch**: 14 Mixins teilen einen `self`-Namensraum (turns ↔ slash, turns ↔ interactions, interactions → goals → cancel). |
| `orchestrator.py` nur 305 LOC | Die Komplexität liegt in `orchestrator_turns.py::send_message` — **eine Funktion mit 1916 LOC** und 20 verschachtelten Closures. |
| Facade-Budget-Test schützt vor Re-Monolithisierung | Der Test (`tests/test_concile_perf.py:1366-1370`) misst nur Fassaden-LOC → **Goodhart**: Er belohnt das Verschieben in Mixins. |

Größte strukturelle Schulden, nach Hebel sortiert:

1. **Keine Provider-Abstraktion** — 8 Adapter ohne gemeinsames Protocol, ~82 Zeilen Provider-String-Branching in 11 Dateien, ≥7 parallele Provider-Tabellen.
2. **God-Functions** im Turn-Pfad, Slash-Handler, Dispatch, Adaptern und UI.
3. **Null Observability** — kein einziges `import logging` im Paket; 188 × `except Exception`, davon 109 direkt mit `pass`.
4. **Operativ unreife Persistenz** — kein Schema-Versioning, keine Retention, kein Backup, Cron nur UTC.
5. **Fehlende Engineering-Leitplanken** — keine CI, kein `pyproject.toml`, kein Linter, **kein TypeScript-Typecheck** (kein `tsconfig.json`; esbuild entfernt Typen nur).

---

## 2. Kennzahlen (Evidenz)

| Metrik | Wert |
|---|---|
| Produktiv-LOC Python / TS | ~30,7k / ~7,0k (+ 1,9k CSS) |
| Funktionen ≥ 400 LOC | 9 (`send_message` 1916, `_execute` 1140, `_run_seat` 931, `codex.run_turn` 586, `_handle_concile_slash` 562, `_execute_app_dispatch` 469, `claude.run_turn` 461, `agy.run_turn` 460, `agy._invoke` 406) |
| `except Exception` / davon mit `pass` | 188 / 109 |
| `import logging` | 0 |
| `Dict[str, Any]`-Annotationen | 571 (genau 1 Dataclass/TypedDict im Paket) |
| `any` im UI-Code | 61–65 |
| Hartkodierte Versionsstrings `1.0.1` | ≥ 10 Stellen (Py, TS, JSON, YAML) |
| Provider-Definitionsorte | ≥ 7 (`db_schema.py:59`, `orchestrator_common.py:88-138`, `orchestrator.py:91-108,290`, `orchestrator_catalog.py:32-42,230-265`, `slash_commands.py:99-124`) |
| Dupliziertes Adapter-Infrastruktur-LOC | ~900 (JSON-RPC-Transport, 3 Warm-Pools, Watchdogs, Policy-Resolver) |
| i18n-Quellen | 4 (`concile/i18n.py`, `ui/src/i18n.ts`, Inline in `_COMMAND_SPECS`, `_EXEC_KIND_BADGE_LABELS`) — bereits gedriftet |

---

## 3. Befunde nach Triage

Schweregrade: **P0** = Sicherheit/Datenintegrität, sofort; **P1** = Fundament, vor neuen Features; **P2** = strukturelle Schuld mit konkretem Risiko; **P3** = Hygiene.

### 3.1 P0 — Sicherheit & Integrität (sofort, je S)

| # | Ort | Befund → Auswirkung | Korrektur |
|---|---|---|---|
| P0-1 | `concile/redaction.py:22-56` | **Redaction-Lücken (verifiziert):** nicht geschwärzt werden `AWS_SECRET_ACCESS_KEY=…`, JSON `{"api_key": "…"}`/`"password"`, `github_pat_…`, `glpat-…`, `sk_live_…`, `hf_…`, `npm_…`, `ya29.…`, Credentials in Nicht-HTTP-URLs (`postgres://user:pw@`), `AccountKey=`, `Cookie:`. Redaction ist laut SECURITY.md die Egress-Grenze zu UI und **anderen Providern** → Secrets wandern seat-übergreifend. | Tabellengetriebene Pattern-Liste mit Positiv-/Negativ-Korpus-Test (gitleaks-Regeln als Vorlage); Keyword-Regex `["']?\s*[:=]`, Suffix-Match `*_secret*`/`*_access_key`, URL-Userinfo für jedes Schema. Performance-Prefilter (`redaction.py:185-245`) beibehalten. |
| P0-2 → **P1** | `concile/proc_utils.py:30-36` | `child_seat_env` kopiert **das komplette `os.environ`** an jedes Child. Full-Access-Seats (`hermes --yolo`, AGY mit Skip-Permissions) sehen alle Provider-Keys sowie `CONCILE_DATA_DIR`. *Nachtrag 2026-12-06:* t3code vererbt ebenfalls die volle Host-Env plus Overlay pro Instanz; eine strikte Allowlist würde Tools brechen, die Agents selbst aufrufen. Daher auf P1 herabgestuft. | **Denylist** für Credentials *anderer* Provider und interne `CONCILE_*`-Variablen, plus deklaratives Env-Overlay pro Provider-Instanz (siehe [T3CODE_PROVIDER_PATTERNS.md](T3CODE_PROVIDER_PATTERNS.md) §2, Korrektur P0-2). |
| P0-3 | `concile/server_dispatch.py:229-243` | `delete_room`: `stop_room_run` wartet nicht, danach sofort `prune_worktrees` + `log.delete_room` + `evict_room_locks`; Fehler werden verschluckt. → Laufende Seat-Threads schreiben in gelöschten Raum / Git in entferntem Worktree (*Inferenz*). | Raum `deleting` markieren, auf Seat-Idle mit Timeout warten, sonst ablehnen. |
| P0-4 | `ui/src/banners.ts:351-359` | Patch-Preview `slice(0, 8000)` **ohne Hinweis** → Nutzer genehmigt `apply_patch` für Inhalt, den er nicht gesehen hat (Dotfiles, CI-Workflows, Mode-Bits). | Sichtbares Truncation-Banner + Dateiliste mit Hervorhebung von Dotfiles/Mode-Änderungen; Approve erst nach „vollständig geladen“. |
| P0-5 | `concile/worktree_manager.py:732,737,799,816,820` | `git diff --binary` ohne `--no-ext-diff --no-textconv --no-color` und feste Prefixes; `worktree add`/`checkout` lösen Repo-Hooks aus. `workspace_evidence.py:211` macht es richtig → inkonsistent. Folge: kaputte Patches bei `color.diff=always`/`diff.noprefix`, Klartext bei git-crypt-Textconv, Hook-Ausführung. | Eine gehärtete `git_utils.run_git()`/`diff_patch()` mit `-c core.hooksPath=/dev/null -c core.fsmonitor=false`, `--end-of-options`, Env-Allowlist; alle direkten `subprocess`-Git-Aufrufe darüber. |
| P0-6 | `concile/http_transport.py:125-127` | CSP ohne `frame-ancestors`, kein `X-Frame-Options` → Clickjacking auf Approve/Apply im HTTP-Modus. | `frame-ancestors 'none'` ergänzen (Einzeiler). |

### 3.2 P1 — Fundament (vor jedem größeren Refactoring)

| # | Ort | Befund → Auswirkung | Korrektur | Aufwand |
|---|---|---|---|---|
| P1-1 | Repo | **Kein Sicherheitsnetz:** keine CI, kein `pyproject.toml`, kein Ruff/Mypy, kein `tsc`. UI-Tests werden ohne `node_modules` still übersprungen; `ui/dist/concile.html` wird nur per Marker-Strings geprüft. | CI: `compileall`, `pytest`, `npm ci && tsc --noEmit && npm run build && git diff --exit-code ui/dist`. `tsconfig.json` strict. Ruff minimal. Node-Tests in CI nicht skippen. | S |
| P1-2 | Paket gesamt | **Null Logging**, 109 stille Swallows. Kritisch: `codex_adapter.py:578` umschließt den gesamten Reader-Loop des *geteilten* App-Servers; Scheduler-Tick (`scheduler.py:826-833`) stirbt still an einer Poison-Row; Lease-Heartbeat (`orchestrator.py:257`) scheitert still → Turn wird ohne Diagnose ausgefenct. | `logging.getLogger("concile.<modul>")`, RotatingFileHandler unter `<data_dir>/logs`, `logger.exception` in allen Swallow-Pfaden, Fehlerzähler in `worker/status`. Scheduler pro Row isolieren. | S–M |
| P1-3 | `event_log.py:292-339`, `db_schema.py:361-408`, `workflows.py:191-208` | **Kein Schema-Versioning** (`user_version` nie gesetzt). Ad-hoc-`ALTER` per `table_info` an 3 Orten, Einmal-Datenfixes laufen **bei jedem Start**, kein Downgrade-Guard. | Nummerierte Migrationen unter `PRAGMA user_version` in `db_schema.py` (einziger Owner), Start abbrechen bei `user_version > known`, Fixture-DB v1.0.0 als Test. | M |
| P1-4 | Persistenz | **Unbegrenztes Wachstum:** `events`, `runs`, `goal_attempts`, `pending_interactions`, `workflows` werden nie bereinigt; `runs.seat_states_json` speichert die volle Antwort doppelt und wird alle 250 ms komplett neu serialisiert. Kein VACUUM/auto_vacuum/Backup/integrity_check. | `partial_text` bei `finish_run` durch `event_id` ersetzen; Retention-Policy + periodischer Pruner im Worker; `auto_vacuum=INCREMENTAL`, `PRAGMA optimize`, Backup via `Connection.backup`. | M |
| P1-5 | `pi_adapter.py:1192-1206,1268-1282`; `agy/claude/hermes close()` | **Prozess-Leaks:** ungebundener Pi-Client wird weder gepoolt noch geschlossen; `terminate_tree(wait=False)` → SIGKILL-Eskalation stirbt mit dem Daemon-Thread, Kinder in eigener Session überleben. | `finally`-Close; beim Shutdown einheitlich `wait=True`. | S |
| P1-7 | `pi_adapter.py:920-923` | *Nachtrag 2026-12-06:* Pi-Turn gilt 80 ms nach `agent_end` heuristisch als beendet → kann Auto-Retry, Compaction oder eingereihte Steers abschneiden. t3code wartet auf `agent_settled` und bestätigt per `get_state` (`!isStreaming && !isCompacting && pendingMessageCount==0`). | Settle-Probe mit Generationszähler statt Timer-Heuristik. | S |
| P1-8 | `acp_adapter.py:981` | *Nachtrag 2026-12-06:* `session/update` ohne aktiven Turn wird verworfen. `agy` und `hermes` antworten nach Ende eines Hintergrundprozesses ohne neuen Prompt erneut auf der Session (in t3code per `enablePostSettleContinuation`/`deferFinalizeForBackgroundWork` behandelt) → diese Agent-Ausgabe geht in Concile still verloren. | Fortsetzungs-Turn bei Updates nach Settlement öffnen (Flag pro ACP-Agent, siehe [T3CODE_PROVIDER_PATTERNS.md](T3CODE_PROVIDER_PATTERNS.md) §5a). | M |
| P1-6 | `orchestrator.py:271-304` | `close()`-Reihenfolge falsch: Adapter zu → Live-States flush → `_pool.shutdown(wait=False)` ohne `cancel_futures`. Eingereihte Seats können nach Adapter-Close starten (*Inferenz*). | Admission stoppen → Runs canceln → Pools `cancel_futures=True` + begrenztes Wait → flush → Adapter schließen. | S |

### 3.3 P2 — Strukturelle Schulden (Refactoring-Kern)

| # | Thema | Befund | Zielbild | Aufwand |
|---|---|---|---|---|
| P2-1 | **Provider-Abstraktion** | Kein Protocol/ABC/Registry. `_invoke_provider` (`orchestrator_turns.py:1256-1431`) ist eine 175-LOC-if-Kette; `run_turn`-Signaturen haben 14–29 kwargs mit abweichenden Session-Parameternamen (`conversation_id`/`thread_id`/`session_id`); `steer`, `cancel`, `list_models`, `capabilities` heterogen; 31 `getattr(adapter, "supports_*")`-Duck-Typing-Abfragen über 21 Flags. Neuer Provider = ≥ 8 Dateien. | `ProviderSpec`-Registry (id, Label, Access-Modi, `Capabilities`-Dataclass, Factory) + `ProviderAdapter`-Protocol mit `TurnRequest`/`TurnResult` (+ `extras`). Ersetzt `_adapter_for`, `_ACCESS_MODES`, `_PROVIDER_LABELS`, `VALID_PROVIDERS`, Close/Cancel/Steer-Ketten. | L |
| P2-2 | **Turn-Pipeline zerlegen** | `send_message` 1916 LOC, 20 Closures mit geteiltem Closure-State, Einrückung bis ~14 Ebenen; nicht isoliert testbar. | `TurnPlan` (Pre-Dispatch) → `RunCoordinator` (`_execute`) → `SeatTurn` (`_run_seat`) → `ProviderInvocation`; Zustand in explizitem `SeatTurnContext`. Funktions-Budget ≤ 150 LOC als Test (ersetzt Fassaden-Budget). | L |
| P2-3 | **Mixins → Komposition** | 14 Mixins mit impliziten `self`-Verträgen (turns nutzt 40 fremde Attribute, interactions 23, catalog 21; 60 Zugriffe auf `log._write/_read` aus 9 Modulen; 14 defensive `getattr(self, "_…")`). Doppelt gesetztes `_interactive_approvals_enabled`. | Services mit Konstruktor-Injection (`GoalService`, `CancelService`, `InteractionService`, Repositories/`UnitOfWork`) und `typing.Protocol`-Ports; Laufzeit-Zyklen über einen `TurnDispatcher`-Port auflösen. | L (mit P2-2) |
| P2-4 | **Shared Provider-Infrastruktur** | JSON-Line-RPC fast identisch in Codex/Pi/ACP (~400 LOC); 3 Warm-Pools mit verschiedenen Regeln (ACP FIFO ohne TTL, ×3 Instanzen → worst case ~130 idle Prozessbäume); Watchdog/stderr-Drain byte-identisch in Claude/Hermes/AGY. Codex-Delta-Callbacks synchron im einzigen Reader-Thread → Head-of-Line-Blocking aller Seats, `"".join(deltas)` alle 150 ms = O(n²). | `JsonLineRpcTransport`, `ProcessPool` (LRU+TTL+Reaper+globales Budget), `OneShotStreamRunner`; Callbacks über Queue entkoppeln. | M |
| P2-5 | **Typisierte Dispatch-API** | `concile_app_dispatch`: 24 Actions, 40 optionale Properties, `payload: object`; Schema deklariert, serverseitig nie validiert; `_execute_app_dispatch` 469-LOC-if-Kette. `/schedule` und `/worktree` doppelt (Slash vs. UI-Action) mit driftenden Defaults. | Request-Dataclass pro Action, Handler-Tabelle, stdlib-Schema-Validator am Eingang; Slash und UI-Dispatch als dünne Adapter auf gemeinsame Domain-Services. | M |
| P2-6 | **State-Machines** | 89 Status-String-Literale in SQL, kein Run-Status-Set, divergierende Terminal-Mengen für Workflows (`{completed,cancelled}` vs. `{failed,rejected,cancelled}`), Goals dürfen jeden nicht-terminalen Übergang. | `enum` + `ALLOWED_TRANSITIONS` je Entität, `CHECK(status IN …)` per Migration. | M |
| P2-7 | **Scheduler** | Cron nur UTC (CET/CEST 1–2 h versetzt, DST-Sprung); `budget_json` mischt Caps, Claim-Lease, Zähler (latentes Lost-Update in `_finish_dispatch`); Crash-Erkennung per `os.kill(pid,0)` → PID-Reuse kann `dispatching` ewig hängen lassen; Leases auf Wanduhr → Laptop-Sleep fenct alle Goals. | `tz`-Spalte (`zoneinfo`), echte Claim-Spalten + `schedule_runs`-Tabelle, Owner-Lease statt PID, Sleep/Wake-Erkennung (monotonic vs. wall). | M |
| P2-8 | **`workflows.py` (1787 LOC)** | God-Class: CRUD, Step-Runner, Verifier, Evidence-Audit, Handover, Export; Templates hartkodiert, Preambles separat in `slash_commands.py`; besitzt eigenes Schema → `event_log_runs.reap` muss `PRAGMA table_info(workflows)` prüfen (Schicht-Inversion). | Split in `workflow_store`/`runner`/`verifier`/`handover`, deklarative Kind-Registry, Schema nach `db_schema`. | M–L |
| P2-9 | **Slash-Commands** | `_COMMAND_SPECS` datengetrieben (48 Specs), aber Parse/Dispatch als `if/elif`; `_handle_concile_slash` 562 LOC mit 22 Zweigen; Namenslisten doppelt. | Handler-Registry `{name: (parser, handler)}` an der Spec. | M |
| P2-10 | **Compat-Fragilität** | Keine Versionserkennung der Provider-CLIs; `_PROVIDER_MIN_VERSIONS` wird nur angezeigt. Undokumentierte Formate geparst (`agy models` Tab-Text, Hermes-YAML per Zeilenparser, `--help`-Substring). AGY-Prompt über argv (`agy_adapter.py:1308`) → E2BIG ab ~1 MiB, Prompt in `ps` sichtbar. | `probe_version()` + Compat-Gate beim Katalog-Load; Prompt per stdin/stream-json. | M |
| P2-11 | **Usage/Kosten** | Nicht normalisiert; Orchestrator fängt camelCase/snake_case ad hoc ab; AGY/Hermes liefern keine Tokens; Pi überschreibt Kosten mit letzter Nachricht (*Inferenz*: Mehrschritt-Turns falsch). | `Usage`-Dataclass, jeder Adapter befüllt sie. | S–M |
| P2-12 | **i18n** | 4 Quellen, bereits Drift (zh-TW „提示模板“ vs. „提示範本“); TS-Parity nicht getestet; hartkodiertes Englisch in `slash_commands.py:936`. | Eine Quelle pro Ebene, Labels nur per Key, Parity-Test für TS. | S |
| P2-13 | **UI-Zustand** | Globale mutable Singletons `S`/`D`/`H` (266 Zugriffe allein in `actions.ts`); `updateBanners()` ~750 LOC; imperatives Rebuild per `innerHTML=''` mit `last*Key`-Strings. | Store mit Selektoren, Banner als Komponenten. | L |

### 3.4 P3 — Hygiene (opportunistisch)

- Versionsstring an ≥ 10 Stellen → eine Quelle (`concile/__init__.py`), Build/Installer injizieren.
- Tests nach Projektphasen benannt (`phase_a`, `p0_rca_fixes`, `p1_integration`) → nach Domäne umsortieren, damit Abdeckung pro Modul sichtbar wird.
- Kapazitäten hartkodiert (Pools 16/24, UDS-Semaphore 64, Workflow-Wait bis 1810 s hält einen UDS-Slot) → Config.
- `f.result()` ohne Timeout im Katalog-Pfad (`orchestrator_catalog.py:372-376`) → hängende Discovery blockiert Send.
- ACP-Rückfragen (`elicitation/create`, z. B. von opencode) werden mit `-32601` abgelehnt (`acp_adapter.py:902-920`), obwohl Concile `user_input`-Interaktionen kennt → auf bestehende Interaktions-Bridge abbilden (*Nachtrag 2026-12-06*).
- Steer ohne Seat fällt auf `"codex"` zurück (`orchestrator_cancel.py:34,90`) → explizit ablehnen.
- stdio-Loop: unbegrenzter Thread pro `tools/call` (`concile_server.py:688-692`); 41 handgebaute JSON-RPC-Envelopes.
- Dedup-LRU (`ledger_interactions.py:63-117`) wird bei jedem Commit invalidiert, Hit-Rate ≈ 0 → entfernen.
- `_write_quiet` wirkt nicht wie dokumentiert (Heartbeats wecken Long-Polls).
- Fehlende FKs (`request_dedup` überlebt `delete_room` inkl. `result_json`).
- Toter, ungetesteter Read-only-Enforcement-Code in AGY/ACP/Claude, weil Resolver diese Modi blocken → löschen oder testen.
- `base_commit` aus Payload ungeprüft an `rev-parse` (`worktree_manager.py:537`) → Hex-Validierung + `--end-of-options`.
- Attachment-Preview wird beim Speichern HTML-escaped und dann per `textContent` gerendert → falsche Schicht.
- UI-Accessibility: Raumzeilen `div.onclick` ohne `role`/`tabindex`, keine `aria-live`-Region, Slash-Popup ohne Combobox-Pattern.
- `ui/package.json`: Caret-Ranges für `marked`/`esbuild`, kein `engines`.

---

## 4. Fehlende Features (per Grep auf Abwesenheit verifiziert)

### Must — betriebliche Grundlagen
| Feature | Status | Warum |
|---|---|---|
| Strukturiertes Logging + Fehlerzähler | fehlt komplett | Ohne das ist jedes Incident-RCA Raterei. |
| Schema-Migrationen mit Downgrade-Guard | fehlt | Jedes Release riskiert die Nutzer-DB. |
| Retention, VACUUM, Backup/Restore, `integrity_check` | fehlt | DB wächst unbegrenzt. |
| Provider-Versionserkennung / Compat-Gate | nur Anzeige | Externe CLIs ändern Formate ohne Vorwarnung. |
| Cron mit Zeitzone | nur UTC | Fehlbedienung für alle Nicht-UTC-Nutzer. |

### Should — Produktwert mit hohem Hebel
| Feature | Status | Anmerkung |
|---|---|---|
| **Provider-Plugin-API / konfigurierbare ACP-Agents** | `AcpAdapter(command=…)` existiert, ist aber nicht konfigurierbar | Fällt fast kostenlos aus P2-1 ab. |
| **Generischer OpenAI-kompatibler HTTP-Provider** | fehlt | Würde lokale Modelle als Seats ermöglichen (z. B. den lokalen Ornith-Endpoint auf `127.0.0.1:8013`, llama.cpp, MLX, Ollama) — ohne Umweg über Pi/OpenCode. |
| Volltextsuche über History | fehlt (kein FTS5) | SQLite-FTS5 ist stdlib-kompatibel. |
| JSON-Export/-Import von Räumen | nur Markdown in die Zwischenablage, Workflow-Export | Nötig für Backup, Teilen, Reproduzierbarkeit. |
| Kosten-/Token-Dashboard pro Seat/Raum | nur Pill pro Nachricht | Setzt P2-11 voraus. |
| Echter Diff-Viewer (Dateiliste, Side-by-Side) | `<pre>`, 8000 Zeichen | Behebt zugleich P0-4. |
| Benachrichtigungen (Turn-Ende, Approval wartet) | fehlt | Approvals laufen sonst in den 120-s-Timeout. |
| Retry/Backoff/Circuit-Breaker auf Orchestrator-Ebene | fehlt (nur `codex_recovery.py`) | Transiente Provider-Fehler beenden den Turn. |
| MCP `notifications/progress`, `outputSchema`, SSE im HTTP-Modus | fehlt, 200-ms-Polling im Host-Modus | Latenz und Last. |
| Konfigurationsdatei | nur 14 Env-Vars + CLI-Flags | Voraussetzung für Plugin-API und Kapazitäts-Tuning. |

### Could — Komfort
- Nachricht editieren / neu generieren / Branch pro Nachricht (Fork nur auf Raumebene).
- Raum-Vorlagen / Personas / Seat-Presets.
- Globale Tastenkürzel, eigener Theme-Umschalter (aktuell nur Host-Theme).
- Run-History pro Schedule, Edit-API für Schedules.
- Vollständige Accessibility (Tastatur, Screenreader).

---

## 5. Empfohlene Reihenfolge (Triage-Roadmap)

Grundsatz: **erst Leitplanken, dann Sicherheit, dann Persistenz, dann Struktur, dann Features.** Strukturelle Refactorings (P2-1..3) ohne CI und Logging sind bei 1916-LOC-Funktionen nicht sicher durchführbar.

### Phase 0 — Leitplanken (1–2 Tage)
- [ ] CI-Workflow: `compileall`, `pytest`, `npm ci`, `tsc --noEmit`, Build + `git diff --exit-code ui/dist/concile.html` — Dateien: `.github/workflows/ci.yml`, `ui/tsconfig.json`, `ui/package.json`. Validierung: grüner Lauf auf `main`. Rollback: Workflow-Datei entfernen.
- [ ] `pyproject.toml` mit Ruff (minimales Regelset, inkl. `BLE001` für blinde Excepts als Report, nicht als Gate).
- [ ] Zentrales `logging` + Ersatz der 109 stillen Swallows durch `logger.exception`/`logger.debug` — Validierung: Fault-Injection-Test für Codex-Reader und Scheduler-Tick erzeugt Logeintrag. Rollback: Revert-Commit (rein additiv).
- [ ] Funktions-LOC-Budget-Test (Report-Modus, Baseline einfrieren, nur Verschlechterung blockieren).

### Phase 1 — Sicherheits-Quick-Wins (2–3 Tage)
- [ ] P0-1 Redaction-Korpus + Patterns (`concile/redaction.py`, neuer Test). Rollback: Revert; Patterns sind additiv.
- [ ] P0-2 (jetzt P1) Env-Denylist + Overlay pro Provider (`concile/proc_utils.py` + Adapter). Validierung: Live-Restart-Skripte unter `scripts/live_restart_*.py`. Rollback: Revert; Risiko = Provider findet Credential nicht → Denylist-Eintrag entfernen.
- [ ] P1-7 Pi-Settlement über `agent_settled` + `get_state` (`concile/pi_adapter.py`).
- [ ] P0-3 `delete_room`-Fencing (`server_dispatch.py`, `orchestrator_cancel.py`).
- [ ] P0-4 Truncation-Banner im Patch-Preview (`ui/src/banners.ts`).
- [ ] P0-5 gehärtete Git-Fassade (`git_utils.py`, `worktree_manager.py`, `workspace_evidence.py`).
- [ ] P0-6 `frame-ancestors 'none'` (`http_transport.py`).
- [ ] P1-5/P1-6 Prozess-Leaks und `close()`-Reihenfolge.

### Phase 2 — Persistenz (1 Woche)
- [ ] P1-3 versionierte Migrationen inkl. v1.0.0-Fixture-Test. Rollback: **vor** Migration automatisches Backup via `Connection.backup` nach `<data_dir>/backups/`; Downgrade = Backup zurückspielen.
- [ ] P1-4 `partial_text`-Dedup, Retention-Pruner, `auto_vacuum`, Backup-Kommando (`concile_server.py --backup`).
- [ ] P2-6 Status-Enums + Transitionstabellen + `CHECK`-Constraints (als Migration).
- [ ] P2-7 Scheduler: `tz`, Claim-Spalten, Owner-Lease.

### Phase 3 — Provider-Schicht (1–2 Wochen)

Detailliertes Zielbild und Schrittplan (S1–S10), angelehnt an t3code: [T3CODE_PROVIDER_PATTERNS.md](T3CODE_PROVIDER_PATTERNS.md).

- [ ] P2-1 `ProviderSpec`-Registry + `ProviderAdapter`-Protocol; Adapter zunächst per dünnem Wrapper anbinden (Strangler), dann Orchestrator-Ketten entfernen.
- [ ] P2-4 `JsonLineRpcTransport`, `ProcessPool`, `OneShotStreamRunner`.
- [ ] P2-10/P2-11 `probe_version()`, `Usage`-Dataclass, AGY-Prompt per stdin.
- [ ] Feature: OpenAI-kompatibler HTTP-Provider + konfigurierbare ACP-Agents als erster Beweis, dass die Registry trägt.

### Phase 4 — Control Plane (2–3 Wochen)
- [ ] Charakterisierungs-Tests für `send_message` (Golden-Event-Sequenzen pro Provider-Fake) **vor** dem Umbau.
- [ ] P2-2 Turn-Pipeline zerlegen; P2-3 Mixins → Services; P2-5 typisierte Dispatch-API; P2-9 Slash-Handler-Registry.
- [ ] Fassaden-LOC-Budget-Test durch Funktions-Budget + Laufzeit-Kopplungs-Check ersetzen.

### Phase 5 — Features & UI
- [ ] FTS5-Suche, JSON-Export/-Import, Diff-Viewer, Kosten-Dashboard, Notifications.
- [ ] P2-13 UI-Store/Komponenten, SSE im HTTP-Modus, Accessibility.
- [ ] P2-8 `workflows.py`-Split mit deklarativer Kind-Registry.

---

## 6. Was bereits gut ist (nicht anfassen)

- Loopback-HTTP-Auth (Host/Origin mit exaktem Port, Single-Use-Capability, HMAC-Proof, `HttpOnly; SameSite=Strict`, strikte CSP), UDS `0600`/`0700` mit Symlink-Refusal.
- Attachments: `O_NOFOLLOW`, dirfd-Walk, MIME + Magic-Byte-Allowlist, Quotas.
- Worktree-Patches: SHA-256-Verifikation, `git apply --check`, Mode-`120000`-Block, Symlink-Prüfung pro Komponente.
- UI-Markdown: rohes HTML escaped, Links auf `https`/`mailto` beschränkt, keine Bildladung, MathML-only KaTeX — kein XSS gefunden.
- Transaktionsdisziplin: `BEGIN IMMEDIATE`, CAS, Fencing-Leases, monotone Terminal-Status-Guards.
- Adapter-Injection über den Orchestrator-Konstruktor (Tests nutzen Fakes statt Mocks).
- Kein stiller Downgrade der Access-Modi nachweisbar; Policy wird doppelt (Katalog + Adapter) und fail-closed geprüft.
