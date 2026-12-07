# Umsetzungsplan Concile v1.1 — Refactoring, Security, Features

- **Stand:** 2026-12-06, Basis `main` @ `0e45d07`
- **Grundlagen:** [REFACTORING_ASSESSMENT_2026-12.md](REFACTORING_ASSESSMENT_2026-12.md) (Befund-IDs P0-x/P1-x/P2-x), [T3CODE_PROVIDER_PATTERNS.md](T3CODE_PROVIDER_PATTERNS.md) (Muster M1–M14, Hook-Analyse §5a)
- **Gültigkeit ab 2026-12-06:** Ziel-Linie ist dieses Repo (`refactor/v1.2`, Basis sota-1.2 + WIP-Snapshot + `origin/main` #11). Abweichungen, Port-Reihenfolge für Welle 0+1 und Nutzerentscheidungen E-1…E-5 stehen in [REFACTORING_DELTA_sota-1.2.md](REFACTORING_DELTA_sota-1.2.md) und haben Vorrang. Release-Kandidat nach Welle 0+1: **1.2.0**; Zielversion der Wellen 2–5: **1.3.0** (E-3b); Task-Branches `refactor/v1.2-<task>`.
- **Aufbau:** §1 Entscheidungen · §2 Delegationsmodell · §3 Gates · §4 Wellen 0–5 · §5 Datei-Ownership (maschinenprüfbar) · Anhang A–C Specs

---

## 1. Entscheidungen

| Thema | Entscheidung | Quelle |
|---|---|---|
| Datenaufbewahrung | **Unbegrenzt.** Kein Löschen von Events, Runs, Goals, Interactions, Workflows. Erlaubt: Doppelspeicherung entfernen (`runs.seat_states_json` → `seat_items`), Backups, manuelle Wartung (VACUUM, integrity_check). | Nutzer |
| Zeitzone | **Immer die Zeitzone des Nutzers.** Erkennung aus `/etc/localtime` → IANA-Name (hier `Asia/Taipei`), Fallback `TZ`, dann `UTC` mit Warnung. Pro Schedule gespeichert (`schedules.tz`), Cron in dieser Zone ausgewertet, alle Zeiten in UI und Slash-Ausgaben lokal. | Nutzer |
| Mehrere Instanzen pro Provider | **Ja, von Anfang an.** Kernstück des Multi-Seat-Konzepts: z. B. zwei Pi-Seats (Cloud und lokaler Endpoint) oder zwei Codex-Accounts im selben Raum. | Nutzer |
| Env-Vererbung an Provider | Host-Env **minus Denylist** (Credential-Variablen anderer Treiber, interne `CONCILE_*` außer `CONCILE_CHILD_SEAT`) **plus Overlay pro Instanz**. Keine strikte Allowlist. | Assessment P0-2 (Nachtrag) |
| Secrets in Instanz-Config | Nie im Klartext in der DB. Overlay-Werte für Secret-Namen nur als Referenz `env:NAME` oder `keychain:SERVICE:ACCOUNT` (macOS `security find-generic-password`). Nicht auflösbar → Instanz `unavailable`. | AGENTS.md 4.4, M1/M3 |
| Reihenfolge | Leitplanken → Security/Bugs → Persistenz → Provider-Schicht → Control Plane → Features. Security nicht am Ende. | Diskussion 2026-12-06 |
| Performance | Jeder Schritt muss das Benchmark-Gate (§3) bestehen: Baseline aus Welle 0 + 10 % Toleranz. | Diskussion 2026-12-06 |
| Zielversion | `1.1.0` (Schema-Änderungen, neue Provider-Konfiguration; abwärtskompatibel für bestehende DBs). | — |

---

## 2. Delegationsmodell

### 2.1 Rollen

- **Koordinator (Hauptsession):** schreibt Briefs, prüft jedes Ergebnis (Diff lesen, Gates selbst ausführen), mergt in den Integrationsbranch, führt alle Schritte mit Vertragscharakter selbst oder mit einem einzelnen Agenten seriell durch.
- **Umsetzungs-Agenten:** je ein Task, eigener Git-Worktree (`isolation: "worktree"`), eigener Branch `refactor/v1.1-<task-id>`, Commits nur dort, kein Push. Ändern **nur** die Dateien ihres Tasks (§5). Liefern: Diff-Zusammenfassung, Gate-Ergebnisse, offene Punkte.

### 2.2 Branches

- Integrationsbranch: `refactor/v1.1` (von `main`).
- Pro Task: `refactor/v1.1-<task-id>` von der aktuellen Spitze von `refactor/v1.1`.
- Merge nach jedem Task einzeln (`--no-ff`), danach volle Gates auf `refactor/v1.1`. Kein Merge nach `main` und kein Push ohne ausdrückliche Freigabe.

### 2.3 Wann parallel, wann seriell

- **Parallel** nur Tasks mit disjunkten Dateimengen (§5 ist maschinenprüfbar).
- **Seriell** (Koordinator oder ein Agent, direkt geprüft): Vertrags- und Querschnittsänderungen — 2A Migrationsrunner, 3A Provider-Vertrag, 3B Orchestrator-Umstellung, gesamte Welle 4.
- **Neue Migrationen** haben feste Nummern (§4, Anhang B), damit parallele Tasks nicht kollidieren.
- **UI-Build:** `ui/dist/concile.html` wird nur im Koordinator nach dem Merge neu gebaut, nie in Agenten-Branches (vermeidet Merge-Konflikte im Artefakt).
- **Geteilte i18n-Dateien** (`concile/i18n.py`, `ui/src/i18n.ts`): nur der in §5 eingetragene Task ändert sie. Andere Tasks liefern neue Keys mit Texten in EN/DE/zh-TW im Bericht; der Koordinator trägt sie nach dem Merge ein.

### 2.4 Brief-Vorlage für Agenten

```
Task <id>: <Titel>
Repo: /Users/jan/gh/concilev1.0.1, Branch refactor/v1.1-<id> (Worktree).
Kontext: docs/REFACTORING_PLAN_v1.1.md §4 <id> und Anhang <x>; Befunde <IDs> im Assessment.
Erlaubte Dateien: <Liste aus §5>. Andere Dateien nicht ändern; wenn nötig, stoppen und melden.
Ziel / Definition of Done: <aus §4>.
Gates: G-test, G-perf, G-sec (+ G-ui falls UI). Ergebnisse mit Zahlen berichten.
Regeln: Python 3.9 stdlib only; bestehende Muster nutzen; keine Stubs/TODOs; kein except-pass ohne Logging;
keine Secrets in Dateien/Logs; i18n EN/DE/zh-TW für Nutzertexte; nicht pushen; ui/dist nicht bauen.
Bericht ≤ 400 Wörter: was geändert, warum, Gate-Ergebnisse, Abweichungen vom Plan.
```

---

## 3. Gates

| Gate | Inhalt | Ab |
|---|---|---|
| **G-test** | `/usr/bin/python3 -m compileall -q concile concile_server.py` und `uv run --with pytest pytest tests/ -q` — 0 Fehler, keine neuen Skips | sofort |
| **G-lint** | `ruff check` mit eingefrorener Baseline: keine neuen Verstöße; `BLE001` (blindes `except`) nur abnehmend | Welle 0 |
| **G-perf** | `tests/test_concile_bench.py` gegen `tests/bench_baseline.json`: 2- und 4-Seat-Mock-Turn (ms Overhead, Schreib-Transaktionen), `concile_app_state` inkrementell/unverändert (Bytes, ms), Leerlauf-Wakeups (0), Katalog warm (ms). Toleranz +10 %; Verbesserungen werden in die Baseline übernommen. Zähler/Bytes absolut gegen die Baseline; timings gated via interleaved A/B against the baseline commit (`scripts/bench.py --ab`). *Rebaseline 2026-12-07 (4A):* the A/B reference moved from `35d78f9` to the 4A merge `dcbc963`; accepted cumulative drift of waves 1–3 vs `35d78f9` (A/B, load ≈ 1.7): turn 2/4 seats +8.4 %/+7.9 % (≈ +0.25 ms per turn, provider registry), catalog warm ≈ +6 % (3M capability-aware slash modes), poll +7 %; 4A's own share vs `4ec43d6` +0.5..+2.9 %, write bytes per turn −19 %. Self-vs-self A/B noise reaches +9.4 %, so the reference is re-recorded at each reviewed wave/task boundary (never to absorb an unexplained regression). *4B (2026-12-07):* write counters grew by design (+1 txn per seat turn, +1 per Autopilot session); *4B-2:* the seat claim moved into the seat-lease transaction, so only +1 per Autopilot session remains (Anhang C.6). Only the six `*_write_txns`/`*_write_bytes` baseline entries were re-recorded each time. *Rebaseline 2026-12-07 (end of 4B):* A/B reference moved to the 4B-2 merge `81ccb41` (load 1.7); 4B's timing share vs `dcbc963`: turn 2 seats +6.6..+7.1 %, 4 seats ±0.4 %, Autopilot +6.3 %, catalog/poll ≤ +1.3 %. *Rebaseline 2026-12-07 (end of wave 4):* reference moved to `884b2a1` after 4C–4F, 4R, 4S; each task passed its own A/B vs `81ccb41` (max. +7.1 %, counters 25/46/52 unchanged). *Rebaseline 2026-12-07 (end of wave 5 and the 6.1 review fixes):* reference moved to `b2d3826`; cumulative drift vs `884b2a1` (A/B, load ≈ 5.5): Autopilot 2 seats × 2 rounds +10.5 %, turn 2/4 seats +9.4 %/+8.4 %, catalog/poll ≤ +1.6 %; counters 25/46/52 and write bytes (±0.2 %) unchanged. Attribution: 5A/5D +6..8 % (synchronous FTS5 triggers of migration 007 index every event insert, ≈ 60 µs/KB; accepted as the cost of full-text search), 5E/5F +2.7..+3.1 % vs `a3b2fc4` (single redacting event writer), each 6.1 fix branch ±0 vs its base (max. +1.3 %). Accepted as explained feature cost, not absorbed as an unexplained regression | Welle 0 |
| **G-sec** | Redaction-Korpus, Git-Härtung, HTTP-Header/CSP, Worktree-Symlink-Tests, Access-Mode-Fail-closed-Tests | Welle 1 |
| **G-ui** | `npm ci && npm run check` (`tsc --noEmit`) `&& npm run build && npm run check:bundle` (Gesamt- und Komponentenbudgets in `ui/bundle-budget.json`: gesamt 512 KiB; katex 180, marked 40, i18n 50, app 200, css 48 KiB — Anhebung eines Komponentenbudgets nur mit Begründung im Commit); `git diff --exit-code ui/dist/concile.html` nach Rebuild (im Koordinator) | Welle 0 |
| **G-replay** | Replay-Fixtures aller Provider deterministisch grün, ohne Sleeps | Welle 0 |
| **G-arch** | Grep-Test: keine Provider-Namen-Literale außerhalb `concile/providers/` (Allowlist schrumpft pro Welle); Funktions-LOC-Budget: keine Funktion wächst, neue Funktionen ≤ 150 LOC | Welle 0 (Report), Welle 3 (blockierend) |

---

## 4. Wellen

Legende pro Task: **Befunde** · **Dateien** (Ownership in §5) · **DoD** · **Validierung** · **Rollback**. `[K]` = Koordinator/seriell, `[A]` = Agent, parallelisierbar innerhalb der Welle.

### Welle 0 — Leitplanken und Baseline

Ziel: Sicherheitsnetz, bevor irgendetwas umgebaut wird. Baseline-Messung **vor** allen anderen Änderungen.

- [x] **0.0 [K] Branch und Baseline.** `refactor/v1.1` anlegen; aktuellen Stand messen (Testlaufzeit, Bench-Werte nach 0C). *Rollback:* Branch löschen.
- [x] **0A [A] CI und Tooling.** Befunde P1-1, P3 (Pins). Neu: `.github/workflows/ci.yml` (macOS-Runner, Python 3.9; Jobs: G-test, G-lint, G-ui), `pyproject.toml` (Ruff-Konfig, Baseline-Datei), `ui/tsconfig.json` (zunächst `strict: true`, `noImplicitAny: false`; Ratchet-Plan im Kommentar), `ui/package.json` (Script `check`, `typescript` exakt gepinnt, `marked`/`esbuild` exakt gepinnt, `engines.node`), `ui/package-lock.json`. Typfehler, die `tsc` meldet, in `ui/src/*.ts` minimal beheben (keine Verhaltensänderung). *DoD:* CI-Datei lokal per `act` nicht nötig; alle Befehle lokal grün. *Validierung:* G-test, G-ui. *Rollback:* Revert, rein additiv.
- [x] **0B [A] Logging und stille Swallows.** Befunde P1-2. Neu: `concile/log.py` (`get_logger(name)`, `RotatingFileHandler` → `<data_dir>/logs/concile.log`, 5 × 5 MiB, Formatter ohne Payloads, Redaction über `redact_text`). Verdrahtung in `concile_server.py`/`worker.py`. Alle 109 `except Exception: pass`/`continue` in `concile/*.py` durch `logger.debug/warning(..., exc_info=True)` ersetzen, **ohne** Kontrollfluss zu ändern. Kritische Pfade (Codex-Reader `codex_adapter.py:578`, Scheduler-Tick, Lease-Heartbeat `orchestrator.py:257`) auf `warning`; Fehlerzähler in `worker/status`. *DoD:* `grep -c "except Exception:" -A1 | grep pass` = 0. *Validierung:* G-test, G-perf (Logging darf Hot-Path nicht verlangsamen: Debug-Level per Default aus); Fault-Injection-Test je kritischem Pfad erzeugt Logeintrag. *Rollback:* Revert.
- [x] **0C [A] Benchmark-Gate.** Neu: `tests/test_concile_bench.py`, `tests/bench_baseline.json`, `scripts/bench.py` (Messung + `--update-baseline`). Misst die in G-perf genannten Werte mit bestehenden Fake-Adaptern; Transaktionszählung über Wrapper um `EventLog._write`. *DoD:* Baseline auf `0e45d07` erfasst; Gate reproduzierbar (3 Läufe, Median). *Validierung:* Gate schlägt bei künstlicher Verlangsamung (+20 %) an. *Rollback:* Revert.
- [x] **0D [A] Replay-Harness und Charakterisierung.** Neu: `tests/replay/` (`transcript.py` NDJSON-Format nach M14: `transcript_start`/`expect_outbound`/`emit_inbound`/`runtime_exit`; `fake_popen.py`; `gates.py` mit `threading.Event`-Gates), `scripts/record_replay.py` (zeichnet Codex/Pi/ACP-JSON-RPC und Claude/AGY/Hermes-stream-json auf; Werte redigiert), `tests/test_concile_characterization.py`: Golden-Sequenzen für `send_message` (1 Seat, 2 Seats parallel, Serial, Cancel während Streaming, Steer, Approval, `/discuss`) über Fake-Adapter. *DoD:* Charakterisierung grün auf unverändertem Code. *Validierung:* G-test, G-replay. *Rollback:* Revert. *Aufnahmen:* Echte Aufzeichnungen gegen die installierten CLIs sind freigegeben (§6). Sie laufen im Koordinator (nicht in Agenten), je Provider die Szenarien „einfacher Turn“, „Cancel während Streaming“, „Steer“ (wo unterstützt) sowie für ACP „Hermes-Fortsetzung nach Hintergrundprozess“ und „opencode-Rückfrage“ mit kurzen Prompts in einem Wegwerf-Workspace unter dem Scratchpad; Fixtures werden vor dem Commit mit `redact_text` und manueller Sichtprüfung auf Secrets/Pfade bereinigt.

### Welle 1 — Security und akute Bugs

Ziel: alle P0-Befunde und die akuten P1-Bugs, klein und unabhängig. Security-Tests werden Teil von G-sec.

- [x] **1A [A] Redaction.** P0-1. `concile/redaction.py`, neu `tests/test_concile_redaction_corpus.py`. Tabellengetriebene Patterns (AWS, JSON-Keys mit Quotes, `github_pat_`, `glpat-`, `sk_live_`, `hf_`, `npm_`, `ya29.`, URL-Userinfo jedes Schemas, `AccountKey=`, `Cookie:`/`Set-Cookie:`, `passwd=`), Positiv- und Negativ-Korpus; bestehenden Prefilter erhalten. *Validierung:* G-sec, G-perf (Redaction < 80 ms / 2000 Strings bleibt). *Rollback:* Revert.
- [x] **1B [A] Git-Härtung.** P0-5, P3 (`base_commit`). `concile/git_utils.py` (`run_git` mit Env-Scrub `GIT_DIR`/`GIT_WORK_TREE`/`GIT_CONFIG_*`, `-c core.hooksPath=/dev/null -c core.fsmonitor=false`, `--end-of-options`; `diff_patch()` mit `--no-ext-diff --no-textconv --no-color --src-prefix=a/ --dst-prefix=b/`), `concile/worktree_manager.py`, `concile/workspace_evidence.py` (alle direkten `subprocess`-Git-Aufrufe über `git_utils`), `base_commit` gegen `^[0-9a-f]{40,64}$`. Tests mit präparierter Git-Config (`color.diff=always`, `diff.noprefix`, Hook-Datei). *Rollback:* Revert.
- [x] **1C [A] HTTP und Patch-Preview.** P0-4, P0-6. `concile/http_transport.py` (`frame-ancestors 'none'`, `X-Frame-Options: DENY`), `ui/src/banners.ts` (Dateiliste, Hervorhebung Dotfiles/Mode-Änderungen/CI-Pfade, sichtbares Truncation-Banner, Approve erst nach vollständigem Laden oder explizitem „trotzdem anwenden“), `ui/src/i18n.ts`. *Validierung:* G-sec (Header-Test), G-ui. *Rollback:* Revert.
- [x] **1D [A] Prozess-Lebenszyklus und Env.** P0-2 (jetzt P1), P1-5 (AGY/Claude/Hermes-Teil), P1-6. `concile/proc_utils.py` (`child_seat_env(driver, overlay)` mit Denylist aus deklarierten `credential_env` je Treiber; ESRCH/EPERM-Unterscheidung, Gruppe-weg-Prüfung vor SIGKILL), `concile/agy_adapter.py`, `concile/claude_adapter.py`, `concile/hermes_adapter.py` (`close()` mit `wait=True`; Probes über `proc_utils` mit `stdin=DEVNULL`), `concile/orchestrator.py` (`close()`-Reihenfolge nach Anhang C §C.5). *Validierung:* G-test, Test „Kind ignoriert SIGTERM“ endet trotzdem; `scripts/live_restart_*.py` manuell (Koordinator). *Rollback:* Revert.
- [x] **1E [A] Pi-Adapter.** P1-5 (Pi-Leak), P1-7 (Settlement). `concile/pi_adapter.py`: ungebundenen Client im `finally` schließen; Turn-Ende über `agent_settled` + `get_state`-Probe (`!isStreaming && !isCompacting && pendingMessageCount==0`), Generationszähler, max. 3 Probes, danach Prozess ersetzen; Steer via `prompt` mit `streamingBehavior:"steer"` prüfen (Pi-Version abhängig). *Validierung:* Replay „agent_end gefolgt von auto_retry“, „Steer während Compaction“. *Rollback:* Revert.
- [x] **1F [A] ACP-Lücken.** P1-8, Elicitation. `concile/acp_adapter.py` (Updates nach Settlement öffnen einen Fortsetzungs-Turn, wenn der Agent als `post_settle_continuation` markiert ist — vorläufig Flag pro Provider-ID, in 3E in Flavors überführt; `elicitation/create` → `user_input`-Interaktion statt `-32601`), `concile/orchestrator_interactions.py` (Abbildung Elicitation-Formular ↔ Interaktion), `concile/ledger_interactions.py` (Kind `elicitation`). *Validierung:* Replay „Hermes antwortet nach Hintergrundprozess“, „opencode Rückfrage Auswahl/Freitext“. *Rollback:* Revert.
- [x] **1G [A] Raum-Löschen und Fail-open-Default.** P0-3, neuer Befund `db_schema.py:365` (Migration-Default `full-access`). `concile/server_dispatch.py` (`delete_room`: Raum `deleting` markieren, Seats stoppen, auf Idle warten mit Timeout 20 s, sonst ablehnen mit klarer Meldung), `concile/orchestrator_cancel.py` (`wait_room_idle(room_id, timeout)`), `concile/db_schema.py` (Default der Spalten-Migration auf `read-only`; bestehende Räume unverändert), `concile/i18n.py`. *Validierung:* Gate-Replay „delete_room während Seat streamt“. *Rollback:* Revert.

Merge-Reihenfolge Welle 1: 1A, 1B, 1C, 1G, 1D, 1E, 1F (1F zuletzt wegen Interaktions-Änderungen).

- [x] **1.R [K] Zwischenrelease 1.0.2** (Nutzerentscheidung §6). Umfang: Welle 0 + Welle 1 (Leitplanken, Logging, Security, Bugfixes; **keine** Schema-Änderung, keine neue Provider-Konfiguration). *Auf der sota-Linie ersetzt durch den Release-Kandidaten `release/v1.2.0` (Entscheidung E-3b, docs/REFACTORING_DELTA_sota-1.2.md).*
  - Versionsstring an allen heutigen Stellen auf `1.0.2` (`concile/__init__.py`, `concile/http_transport.py`, `concile/codex_adapter.py`, `concile/acp_adapter.py`, `ui/package.json`, `ui/src/state.ts`, `ui/src/main.ts`, `plugins/*/plugin.json`, `plugins/hermes/plugin.yaml`); die eine Quelle folgt erst in 5C.
  - `CHANGELOG.md` (Security-Abschnitt mit Befund-IDs, ohne Exploit-Details), `SECURITY.md` (Redaction-Umfang, Git-Härtung, Frame-Schutz, Env-Denylist), READMEs EN/DE/zh-TW nur wo Verhalten sich ändert.
  - `ui/dist/concile.html` neu bauen (Koordinator), Bundle < 400 KiB.
  - *Validierung:* G-test, G-perf, G-sec, G-ui, G-replay mit echten Aufnahmen; `scripts/live_restart_*.py` gegen alle installierten Provider; Upgrade-Test gegen **Kopie** von `~/.concile/concile.db`.
  - *Auslieferung:* Release-Branch `release/v1.0.2` von `refactor/v1.1` nach Welle 1. Merge nach `main`, Tag `v1.0.2` und Push **nur nach ausdrücklicher Freigabe**.
  - *Rollback:* Tag `v1.0.1` auschecken bzw. Installer erneut ausführen; keine DB-Migration in 1.0.2, daher kein DB-Rollback nötig.
- Welle 2 baut danach auf `refactor/v1.1` (inkl. 1.0.2-Stand) weiter.

### Welle 2 — Persistenz

- [x] **2A [K] Migrationsrunner.** Anhang B §B.1. `concile/db_schema.py` (Runner, Migration 001 = Baseline v1.0.1, die bisherigen Ad-hoc-ALTERs und Einmal-Fixes darin konsolidiert), `concile/event_log.py` (Migrationscode entfernt, Runner aufrufen), `concile/workflows.py` (Schema nach `db_schema`), `concile/event_log_runs.py` (Schicht-Inversion `PRAGMA table_info(workflows)` entfernen), neu `tests/fixtures/db_v1_0_1.sql` + `tests/test_concile_migrations.py`. *DoD:* frische DB und v1.0.1-DB landen auf identischem Schema; zweiter Start führt keine Fixes erneut aus; `user_version > known` bricht mit Meldung ab; automatisches Backup vor Migration. *Rollback:* Backup-Datei zurückspielen (Anleitung in `docs/INSTALLATION.md`).
- [x] **2B [A] Status-Enums und Übergänge.** P2-6. Migration **002**. `concile/ledger_common.py` (Enums + `ALLOWED_TRANSITIONS` für Run, Goal, Interaction, Workflow; `transition()`), `concile/ledger_goals.py`, `concile/ledger_interactions.py`, `concile/event_log_runs.py`, `concile/workflows.py` (Status-Teile). Migration 002: `CHECK(status IN …)` per Tabellen-Neuaufbau. *Validierung:* G-test, Test pro unerlaubtem Übergang. *Rollback:* Backup.
- [x] **2C [A] Scheduler.** P2-7, Nutzerentscheidung Zeitzone. Migration **003**. `concile/scheduler.py`, `concile/scheduler_admission.py`, `concile/cron_expr.py` (zoneinfo, DST-Lücke → nächster gültiger Zeitpunkt, Überlappung → nur erstes Vorkommen), `concile/ledger_leases.py` (Owner-Lease statt `os.kill(pid,0)`; Sleep/Wake-Erkennung über monotonic-vs-wall-Delta), `concile/slash_commands.py` (nur `/schedule`-Usage-Texte), `concile/i18n.py`. Migration 003: `schedules.tz`, Claim-Spalten, Tabelle `schedule_runs`, Daten aus `budget_json` übernommen. *Validierung:* Cron-Tests für `Asia/Taipei` (kein DST) und `Europe/Berlin` (DST-Wechsel); Poison-Row-Test. *Rollback:* Backup.
- [x] **2D [A] DB-Wartung.** Neu `concile/db_maintenance.py`; `concile_server.py` (`--backup`, `--maintenance` = `integrity_check` + `PRAGMA optimize` + optional `VACUUM` + Umstellung `auto_vacuum=INCREMENTAL`), `docs/INSTALLATION.md`. Kein Löschen von Daten (Entscheidung §1). *Validierung:* Backup lässt sich öffnen und hat gleiches Schema. *Rollback:* Revert.

2B, 2C, 2D parallel nach 2A.

### Welle 3 — Provider-Schicht

- [x] **3A [K] Provider-Vertrag, Registry, Instanzen.** Anhang A. Migration **004** (`provider_instances`). Neu: `concile/providers/__init__.py`, `base.py` (Capabilities, TurnInput, Events, Protocols), `registry.py` (`DRIVERS`, `build_instance()` → Instance | Unavailable, Default-Instanz je Treiber mit ID = Treibername), `instances.py` (Laden/Speichern, Secret-Referenzen), `env.py`, `failure.py` (ProviderFailure, Klassifikation), `usage.py` (Usage-Normalisierung), `compat.py` + `compat.json`; Wrapper je bestehendem Adapter in `concile/providers/legacy_wrappers.py`. Seat-Config bekommt `instance` (Default = `provider`) in `db_schema.sanitize_seat_configs`. Tests: vollständige Caps je Treiber, Instanz-Auflösung, Secret-Referenz-Fehler → unavailable. *DoD:* keine Verhaltensänderung, Charakterisierung unverändert grün. *Rollback:* Revert + Backup (Migration 004 additiv).
- [x] **3B [K] Orchestrator auf Registry.** P2-1. `concile/orchestrator.py`, `orchestrator_common.py`, `orchestrator_catalog.py`, `orchestrator_cancel.py`, `orchestrator_turns.py` (`_invoke_provider` → `instance.session.start_turn`), `orchestrator_goals.py` (Codex-Sonderpfade → Capability `durable_goal`), `server_dispatch.py` (Instanz-CRUD-Actions), `concile/slash_commands.py` (Provider-Tabellen → Registry). Parallele Tabellen löschen. *Validierung:* G-arch blockierend (Allowlist: nur `concile/providers/`, `db_schema.py` Default-Seats), Charakterisierung, G-replay, G-perf. *Rollback:* Revert.
- [x] **3C [A] JsonRpcConnection.** M4. Neu `concile/providers/transport/jsonrpc.py` + `tests/test_concile_jsonrpc.py` (Routing, Pending-Cleanup, Once-Termination, stderr-Tail, Overload-Antwort, Handler-Isolation, FIFO-Writer, Per-Seat-Dispatch-Queues). *Rollback:* Revert.
- [x] **3D [A] Codex auf Transport + Schema.** M4, M6. `concile/codex_adapter.py`, `concile/codex_recovery.py`, neu `scripts/gen_codex_protocol.py`, `concile/providers/codex/_generated/` (aus `codex app-server generate-json-schema` der installierten CLI; Header mit Version). Delta-Callbacks über Queue, O(n²)-Join entfernen. Nach 3C.
- [x] **3E [A] Pi auf Transport.** `concile/pi_adapter.py`. Nach 3C.
- [x] **3F [A] Generischer ACP-Adapter + Flavors.** M5, §5a der Musteranalyse. `concile/acp_adapter.py` → `concile/providers/acp/adapter.py`, `flavors.py` (die ~10 relevanten Hooks), Registry-Einträge opencode/agy_acp/hermes_acp; Hermes-Erkennung über `initialize`-Antwort; eigene ACP-Agents über Instanz-Config. Nach 3C.
- [x] **3G [A] OneShot-Runner.** `concile/providers/transport/oneshot.py`; `concile/claude_adapter.py`, `concile/hermes_adapter.py`, `concile/agy_adapter.py` (Watchdog/stderr-Drain vereinheitlicht; AGY-Prompt per stdin statt argv).
- [x] **3H [A] OpenAI-kompatibler HTTP-Treiber.** Neu `concile/providers/openai_http/` (urllib, SSE-Streaming, `/v1/models`, Usage aus Response; Instanz-Config `base_url`, `api_key` als Secret-Referenz). Erste Instanz-Vorlage für lokale Endpoints. Nur `read-only` (keine Tools → kein Workspace-Zugriff); Capabilities ehrlich (kein Steer, Interrupt = Verbindung schließen).
- [x] **3I [A] Instanz-UI.** `ui/src/provider_panel.ts`, `ui/src/sidebar.ts` (Seat-Dialog: Instanz-Auswahl), `ui/src/types.ts`, `ui/src/i18n.ts`. Secrets nur als Referenz eingebbar.
- [x] **3J [K] SessionPool.** M13. Neu `concile/providers/pool.py`; Warm-Pools in AGY, Pi, ACP ersetzen. Nach 3D–3G (dieselben Dateien).

Reihenfolge: 3A → 3B → 3C → {3D, 3E, 3F, 3G, 3H, 3I} parallel → 3J.

### Welle 4 — Control Plane (seriell)

- [x] **4A [K] Coalescer und `seat_items`.** M9, P1-4 (Doppelspeicherung). Migration **005**. Neu `concile/turns/coalescer.py`; `concile/event_log_runs.py` (Snapshot-Upserts pro Item statt `seat_states_json`-Vollserialisierung; `seat_states_json` nur noch Status/Offsets), `orchestrator_turns.py` (Emit über Coalescer). *Validierung:* G-perf muss **besser** werden (Schreibvolumen); Charakterisierung.
- [x] **4B [K] Effects und Barriere.** Anhang C. Migration **006**. Neu `concile/turns/effects.py` (Tabelle, Claim, Worker), `server_dispatch.py` (`delete_room` als Plan), `orchestrator.py` (Start-/Shutdown-Reihenfolge), Recovery-Klassifikation. *Validierung:* G-perf (≤ 2 zusätzliche kleine Transaktionen pro Seat-Turn, im Budget), Replay „Absturz mitten im Turn“. *Umsetzung 2026-12-07:* Anhang C (umgeschrieben, Abweichungen dort); Barriere in `orchestrator_cancel.py`, Start-/Shutdown-Reihenfolge in `orchestrator_lifecycle.py` (Fassade bleibt < 350 Zeilen); Replay `test_send_message_crash_mid_turn_recovered_on_restart` (SIGKILL des Owner-Prozesses mitten im Streaming).
- [x] **4C [K] `send_message` zerlegen.** P2-2. Neu `concile/turns/plan.py` (`plan_round(state, cmd) -> RoundPlan`, rein), `coordinator.py`, `seat_turn.py`; `orchestrator_turns.py` schrumpft auf Fassade. Funktionsbudget ≤ 150 LOC für neue Funktionen.
- [x] **4D [K] Mixins → Services.** P2-3. `orchestrator_*.py` → Services mit Konstruktor-Injection und `Protocol`-Ports; Laufzeit-Zyklen turns↔slash/interactions über `TurnDispatcher`-Port. Fassaden-LOC-Test durch Funktionsbudget + Kopplungs-Test ersetzen (`tests/test_concile_perf.py`).
- [x] **4E [A] Typisierte Dispatch-API.** P2-5. `server_dispatch.py`, `concile_server.py` (Schema), neu `concile/dispatch_models.py`. Request-Dataclass pro Action, Handler-Tabelle, stdlib-Validator. Nach 4D.
- [x] **4F [A] Slash-Handler-Registry.** P2-9. `slash_commands.py`, `orchestrator_slash.py`. Parallel zu 4E (disjunkt).

### Welle 5 — Features, UI, Hygiene

Parallel, disjunkt (*Reihenfolge 2026-12-07, Koordinator:* 5A, 5B, 5D parallel → 5C (i18n eine Quelle, nachdem 5A/5B/5D ihre Schlüssel ergänzt haben) → 5E (UI, braucht 5A-Aktionen und 5C-Keys); neue i18n-Schlüssel aus 5A/5B/5D sind additive Einträge in `concile/i18n.py`, Konflikte löst der Koordinator):

- [x] **5A [A] Suche + Export/Import.** FTS5-Index über `events` (Migration **007**, Trigger), Action `search`; JSON-Export/-Import von Räumen (`concile/room_io.py`). UI-Teil in 5E.
- [x] **5B [A] Workflows aufteilen.** P2-8. `concile/workflows.py` → `concile/workflow/{store,runner,verifier,handover,kinds}.py`; deklarative Kind-Registry inkl. Preambles aus `slash_commands.py` (nach 4F).
- [x] **5C [A] i18n eine Quelle + Version.** P2-12, P3. Labels nur per Key; TS-Parity-Test; Versionsstring aus `concile/__init__.py`, Build/Installer injizieren. Dazu die englischen Seat-Fehlertexte der Control Plane (`EffectBusy` „Seat … is busy in effect …“, wie zuvor der Lease-Konflikt) über i18n-Keys.
- [x] **5D [A] Retry/Backoff.** Generisch über `ProviderFailure.retryable`/`reset_at`; Policy pro Instanz.
- [x] **5E [A] UI-Ausbau.** P2-13 und Features: Store mit Selektoren, Banner-Komponenten, Diff-Viewer vollständig, Kosten-Dashboard pro Seat/Instanz (aus normalisierter Usage), Notifications (Turn-Ende, Approval wartet), Suche/Export-UI, Accessibility (Rollen, Tastatur, `aria-live`), SSE im HTTP-Modus.

### Abschluss

- [x] **6.0 [K]** Version 1.1.0 an allen Stellen (eine Quelle nach 5C), `CHANGELOG.md`, READMEs (EN/DE/zh-TW), `docs/ARCHITECTURE.md` neu, `docs/PROVIDERS_AND_SLASH.md` (Instanzen, eigene ACP-Agents, OpenAI-HTTP-Treiber). *Erledigt 2026-12-07: released as 1.3.0 per E-3b (`scripts/bump_version.py 1.3.0`); CHANGELOG `[1.3.0]`, READMEs EN/DE/zh-TW, `docs/ARCHITECTURE.md` neu geschrieben, `docs/PROVIDERS_AND_SLASH.md` ergänzt (eigene ACP-Agents, AGY-Native-Slash mit offenem Live-Test für stream-json).*
- [x] **6.1 [K]** Unabhängiger Review des Gesamtdiffs (Security + Korrektheit), Live-Restart-Skripte gegen echte CLIs, Upgrade-Test mit Kopie der echten `~/.concile/concile.db` (nur Kopie, nie das Original). *Erledigt 2026-12-07:* vier unabhängige Reviews (Security, Turn-Engine, Provider/Migrationen, UI) über `0b255ee..4b63554`; alle Befunde behoben (Branches 61ui, 61engine, 61sec, 61acp, 61cli, 61follow). Live: alle Provider bestehen die Restart-Skripte; AGY-Native-Slash auf stream-json verifiziert (docs/PROVIDERS_AND_SLASH.md §3.1); Upgrade 0→7 auf zwei Read-only-Kopien der echten DB (SQLite 3.54/3.50) sauber, Kopien gelöscht; Befunde daraus in 61final behoben.
- [x] **6.2** Merge nach `main` und Push nur nach Freigabe. *Freigegeben und umgesetzt 2026-12-08: `main` per Fast-Forward auf 1.3.0, Tag `v1.3.0`.*

---

## 5. Datei-Ownership je Welle (maschinenprüfbar)

Regel: Innerhalb einer Parallelgruppe darf keine Datei zwei Tasks gehören. Neue Dateien sind mit `+` markiert. Prüfung: `scripts/check_plan_ownership.py` (wird in 0.0 angelegt) oder per Hand.

```ownership
wave0: 0A ui/tsconfig.json+ ui/package.json ui/package-lock.json pyproject.toml+ .github/workflows/ci.yml+ ui/src/*.ts(typfixes)
wave0: 0B concile/log.py+ concile/*.py(except-sweep) concile_server.py
wave0: 0C tests/test_concile_bench.py+ tests/bench_baseline.json+ scripts/bench.py+
wave0: 0D tests/replay/+ scripts/record_replay.py+ tests/test_concile_characterization.py+
wave1: 1A concile/redaction.py tests/test_concile_redaction_corpus.py+
wave1: 1B concile/git_utils.py concile/worktree_manager.py concile/workspace_evidence.py
wave1: 1C concile/http_transport.py ui/src/banners.ts ui/src/i18n.ts
wave1: 1D concile/proc_utils.py concile/agy_adapter.py concile/claude_adapter.py concile/hermes_adapter.py concile/orchestrator.py
wave1: 1E concile/pi_adapter.py
wave1: 1F concile/acp_adapter.py concile/orchestrator_interactions.py concile/ledger_interactions.py
wave1: 1G concile/server_dispatch.py concile/orchestrator_cancel.py concile/db_schema.py concile/i18n.py
wave2b: 2B concile/ledger_common.py concile/ledger_goals.py concile/ledger_interactions.py concile/event_log_runs.py concile/workflows.py
wave2b: 2C concile/scheduler.py concile/scheduler_admission.py concile/cron_expr.py concile/ledger_leases.py concile/slash_commands.py concile/i18n.py
wave2b: 2D concile/db_maintenance.py+ concile_server.py docs/INSTALLATION.md
wave3b: 3D concile/codex_adapter.py concile/codex_recovery.py scripts/gen_codex_protocol.py+ concile/providers/codex/+
wave3b: 3E concile/pi_adapter.py
wave3b: 3F concile/acp_adapter.py concile/providers/acp/+
wave3b: 3G concile/providers/transport/oneshot.py+ concile/claude_adapter.py concile/hermes_adapter.py concile/agy_adapter.py
wave3b: 3H concile/providers/openai_http/+
wave3b: 3I ui/src/provider_panel.ts ui/src/sidebar.ts ui/src/types.ts ui/src/i18n.ts
wave4b: 4E concile/server_dispatch.py concile_server.py concile/dispatch_models.py+
wave4b: 4F concile/slash_commands.py concile/orchestrator_slash.py
wave5a: 5A concile/migrations_007_search.py+ concile/db_schema.py concile/search.py+ concile/room_io.py+ concile/dispatch_models.py concile/server_dispatch.py concile_server.py
wave5a: 5B concile/workflows.py concile/workflow/+ concile/slash/workflow.py
wave5a: 5D concile/providers/failure.py concile/providers/retry.py+ concile/providers/drivers.py concile/turns/seat_turn.py concile/autopilot.py concile/turns/coordinator.py
wave5b: 5C concile/i18n.py ui/src/i18n.ts concile/__init__.py scripts/bump_version.py ui/build.mjs
wave5c: 5E ui/src/*.ts ui/src/*.css
```

Hinweis Welle 0: 0B ändert viele `concile/*.py`; 0A berührt nur UI-Typfixes und Tooling, 0C/0D nur Tests/Skripte → disjunkt. 0B wird **zuerst** gemergt.
Hinweis Welle 1: 1F und 2B teilen `ledger_interactions.py` — verschiedene Wellen, kein Konflikt. 1G und 2C teilen `concile/i18n.py` — verschiedene Wellen.

---

## 6. Nutzerentscheidungen zum Ablauf

| Punkt | Status |
|---|---|
| **Commits und Branches:** Agenten committen auf `refactor/v1.1-*`, Koordinator mergt nach `refactor/v1.1`. Kein Push, kein Merge nach `main` ohne Freigabe. | Regel gesetzt; Start von Welle 0 wird mit dem Startprompt der neuen Session freigegeben |
| **Externe Provider-Tests** (echte Replay-Aufnahmen in 0D, Live-Restart-Skripte in 1D und 6.1) gegen die installierten CLIs | **Erlaubt** (2026-12-06). Kontingent sparsam: je Provider nur die Szenarien aus 0D, kurze Prompts. |
| **Zwischenrelease 1.0.2** mit Security- und Bugfixes | **Gewünscht** (2026-12-06) → Schritt 1.R |

---

## Anhang A — Spec: Provider-Vertrag und Instanzen

### A.1 Begriffe

- **Treiber (driver):** Code für ein Protokoll/CLI (`codex`, `claude`, `pi`, `agy`, `hermes`, `acp`, `openai_http`). Genau einer pro Art, registriert in `DRIVERS`.
- **Instanz (instance):** konfigurierter Treiber mit eigener ID, Label, Config, Env-Overlay. Mehrere pro Treiber erlaubt. Default-Instanz je Treiber mit `instance_id == driver` (abwärtskompatibel zu `seat.provider`). ACP-Agents sind Instanzen des Treibers `acp` mit `config.command`, `config.args`, `config.flavor` (`opencode`, `agy`, `hermes`, `generic`).
- **Seat:** Platz in einem Raum; referenziert `instance` (neu) und behält `provider` (= Treiber, für Anzeige und Migration).
- **SeatSession:** laufende Verbindung einer Instanz für einen Seat; vom `SessionPool` verwaltet.

### A.2 Tabelle `provider_instances` (Migration 004)

```sql
CREATE TABLE provider_instances (
  instance_id   TEXT PRIMARY KEY,           -- [a-z0-9][a-z0-9_-]{0,47}
  driver        TEXT NOT NULL,
  label         TEXT NOT NULL,
  config_json   TEXT NOT NULL DEFAULT '{}', -- treiberspezifisch, vom Treiber validiert
  env_json      TEXT NOT NULL DEFAULT '[]', -- [{"name":..,"value":..}|{"name":..,"ref":"env:X"|"keychain:S:A"}]
  enabled       INTEGER NOT NULL DEFAULT 1,
  created_at    REAL NOT NULL,
  updated_at    REAL NOT NULL
);
```

- Default-Instanzen werden beim Start angelegt, wenn sie fehlen; nie überschrieben.
- Validierung beim Speichern: `env_json`-Einträge, deren Name auf `(?i)(key|token|secret|password|passwd|credential)` passt, müssen `ref` statt `value` nutzen; sonst Ablehnung.
- `seat_configs_json` je Seat: neues Feld `instance` (fehlt → `provider`).

### A.3 Python-Vertrag

Grundlage: Skizze in [T3CODE_PROVIDER_PATTERNS.md](T3CODE_PROVIDER_PATTERNS.md) §3.2. Ergänzungen:

```python
class ProviderDriver(Protocol):
    kind: str
    label: str
    multi_instance: bool
    credential_env: FrozenSet[str]          # für Denylist anderer Treiber
    def default_config(self) -> dict: ...
    def validate_config(self, config: dict) -> dict: ...           # raise ValueError
    def probe(self, inst: "InstanceSpec") -> "ProbeResult": ...    # passiv: Binary, --version, ≤ 4 s
    def capabilities(self, inst: "InstanceSpec") -> Capabilities: ...
    def open_session(self, inst: "InstanceSpec", seat: "SeatRef") -> SeatSession: ...
    def list_models(self, inst: "InstanceSpec", *, refresh: bool = False) -> List["ModelInfo"]: ...

@dataclass(frozen=True)
class ProbeResult:
    status: Literal["ready", "unavailable", "unsupported_version"]
    version: Optional[str]
    reason: str = ""                                    # kuratiert, redigiert
```

Pflichtregeln (Tests):

1. `build_instance()` wirft nie; Fehler → `Unavailable(reason)` + Log.
2. Jeder Terminal-Pfad liefert genau ein `TurnTerminal`; offene `RuntimeRequest`s werden dabei geschlossen.
3. `emit` blockiert nie den Reader; Events gehen über eine Queue pro Seat.
4. Nur nativ erzwungene Access-Modi in `Capabilities.access_modes`; nicht angebotene gespeicherte Modi → Fallback `read-only`.
5. Cancel erst nach `TurnStarted` an den Provider senden; davor nur lokal vormerken (Early-Stop-Regel).
6. Fehler werden zu `ProviderFailure(cls, message≤4096, code, retryable, reset_at)`; `usage_limit` bei Quota/Rate-Limit.
7. Kein Provider-Name außerhalb `concile/providers/` (G-arch).

### A.4 Env-Aufbau (`providers/env.py`)

```
env = dict(os.environ)
for name in union(d.credential_env for d in DRIVERS.values() if d.kind != inst.driver): env.pop(name, None)
for name in [n for n in env if n.startswith("CONCILE_") and n != "CONCILE_CHILD_SEAT"]: env.pop(name)
for entry in inst.env: env[entry.name] = entry.value or resolve_ref(entry.ref)   # Fehler → Unavailable
env["CONCILE_CHILD_SEAT"] = "1"
```

`resolve_ref`: `env:NAME` → `os.environ[NAME]`; `keychain:SERVICE:ACCOUNT` → `security find-generic-password -s SERVICE -a ACCOUNT -w` (Timeout 5 s, Ergebnis nie geloggt).

### A.5 Kompatibilität (`compat.json`)

```json
{"codex":  {"pattern": "^codex-cli (\\d+\\.\\d+\\.\\d+)$", "ranges": [{"lt": "0.150.0", "status": "unsupported"}]},
 "claude": {"pattern": "^(\\d+\\.\\d+\\.\\d+)", "ranges": []}}
```

Status `broken`/`unsupported` → Instanz nicht startbar, Katalog zeigt Grund. Optionaler Override `<data_dir>/compat.local.json`. Werte werden in 3A aus `_PROVIDER_MIN_VERSIONS` übernommen.

---

## Anhang B — Spec: Datenbank

### B.1 Migrationsrunner

- Quelle der Wahrheit: `PRAGMA user_version`.
- `MIGRATIONS: List[Tuple[int, str, Callable[[sqlite3.Connection], None]]]` in `db_schema.py`, streng aufsteigend.
- Start: `v = user_version`. Wenn `v > max(MIGRATIONS)` → Abbruch mit Meldung „DB ist neuer als diese Concile-Version“ (kein Schreibzugriff). Wenn `v < max` → zuerst Backup (`Connection.backup` nach `<data_dir>/backups/concile-<UTC-ts>-v<v>.db`, Modus 0600), dann jede ausstehende Migration in eigener `BEGIN IMMEDIATE`-Transaktion inkl. `PRAGMA user_version = n`.
- Nebenläufigkeit: Runner nimmt den bestehenden Worker-`flock`; zweiter Prozess wartet und findet danach `user_version == max`.
- Migration 001: erkennt v1.0.1-Schema (oder leer) und bringt es idempotent auf Baseline; enthält alle bisherigen Ad-hoc-`ALTER`s und Einmal-Fixes (Legacy-Dedup, Worktree-Backfill, Workflow-`LIKE`-Scan) genau einmal.
- Backups werden nie automatisch gelöscht (Entscheidung unbegrenzte Aufbewahrung); `--maintenance` meldet Gesamtgröße.

| Nr. | Task | Inhalt |
|---|---|---|
| 001 | 2A | Baseline v1.0.1 |
| 002 | 2B | `CHECK(status IN …)` für runs, goals, goal_attempts, pending_interactions, workflows |
| 003 | 2C | `schedules.tz`, `claim_owner`, `claim_slot`, `claimed_at`; Tabelle `schedule_runs` |
| 004 | 3A | `provider_instances` |
| 005 | 4A | `seat_items` |
| 006 | 4B | `effects` |
| 007 | 5A | FTS5 `events_fts` + Trigger |

### B.2 Zeitzone

- `detect_user_tz()`: `os.readlink('/etc/localtime')` → Teil nach `zoneinfo/`; validieren mit `zoneinfo.ZoneInfo`; Fallback `TZ`; Fallback `UTC` + Warnung im Log und in `--status`.
- Migration 003 setzt `tz` bestehender Schedules auf die erkannte Zone (Nutzerentscheidung: immer Nutzer-Zeitzone). Hinweis im Changelog: bestehende Cron-Ausdrücke wurden bisher als UTC interpretiert und gelten ab 1.1.0 lokal; die Migration rechnet **nicht** um, sondern meldet betroffene Schedules einmalig im Raum.
- `next_run_at` bleibt Epoch-UTC (REAL); Berechnung über `datetime(..., tzinfo=ZoneInfo(tz))`.
- DST-Lücke → nächster gültiger Zeitpunkt; DST-Überlappung → erstes Vorkommen (Taipei ohne DST, Tests mit `Europe/Berlin`).

### B.3 Status-Enums (2B)

Werte per Grep über alle Status-Literale am Stand `0e45d07` erhoben (`event_log_runs.py:103-139,420`, `ledger_common.py:25-50`, `workflows.py`, `ledger_interactions.py`):

| Entität | Werte | Terminal | Übergänge |
|---|---|---|---|
| run (`runs.status`) | `running, completed, partial_error, error, cancelled, interrupted` (+ `failed`, falls die Aufrufstellen es noch setzen; 2B prüft das) | alle außer `running` | `running → *`; terminal ist final. *Korrektur 2026-12-06:* `_summarize_seat_states_status` (`event_log_runs.py:67-79`) vergibt `partial_error` und `error`; eine echte v1.0.1-DB enthält beide. 2B erhebt die Wertemenge aus Code **und** einer Kopie einer echten DB, bevor die `CHECK`-Constraint geschrieben wird; unbekannte Altwerte brechen die Migration nicht ab, sondern werden protokolliert und auf den nächstliegenden Terminalwert abgebildet (Originalwert samt `run_id` im Log und im Migrationsbericht). |
| seat-run (in `seat_states_json`, ab 4A `seat_items`/Seat-Status) | `queued, running, streaming, completed, error, interrupted, cancelled` | `completed, error, interrupted, cancelled` | `queued → running → streaming`; jeder nicht-terminale → jeder terminale; terminal ist final (heutige Monotonie-Guards `event_log_runs.py:420` werden zur Tabelle) |
| goal | offen: `created, active, pause_requested, clear_requested, paused, waiting_approval, waiting_input, blocked, interrupted, usage_limited, budget_limited, needs_reconcile, verifying`; terminal: `completed, cancelled, failed` | `completed, cancelled, failed` | Tabelle wird in 2B aus `ledger_goals.py`-Aufrufstellen abgeleitet; heute ist jeder Übergang zwischen offenen Zuständen erlaubt — 2B schränkt nur ein, was die Charakterisierung als unbenutzt zeigt |
| interaction | `pending, resolved, expired, cancelled` | alle außer `pending` | `pending → *` |
| workflow | `created, pending, running, paused, verifying, needs_handover, completed, failed, rejected, cancelled` | `completed, failed, rejected, cancelled` (heute widersprüchlich: `workflows.py` kennt nur `{completed, cancelled}`, `reap` `{failed, rejected, cancelled}`) | in 2B aus `step_workflow`/`run_verifier` abgeleitet |

Unerlaubte Übergänge werfen `InvalidTransition` und werden geloggt. Seat-Run-Werte bleiben String-kompatibel (`str`-Enum), damit UI und bestehende DB-Inhalte unverändert lesbar sind.

### B.4 `seat_items` (Migration 005)

```sql
CREATE TABLE seat_items (
  run_id TEXT NOT NULL, seat_handle TEXT NOT NULL, item_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('text','reasoning','tool')),
  text TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, updated_at REAL NOT NULL,
  PRIMARY KEY(run_id, seat_handle, item_id)
);
```

*Umsetzung 4A (2026-12-07), bewusste Abweichungen:* Schlüssel `(run_id, seat_handle, kind)` mit `kind IN ('text','reasoning','activity')` statt `item_id`/`tool` — der Seat-Zustand kennt pro Seat genau einen Text-, einen Reasoning- und einen Activity-String (aktuelle Statuszeile); Tool-Items liegen als Events vor, nicht im Seat-Zustand. Zusätzlich `partial_event_id`, `checkpoint_seq` (Crash-Recovery, Delta 4A) und `snapshot_seq` (neuester Snapshot gewinnt), `ON DELETE CASCADE` an `runs`. Flush-Fenster bleibt 250 ms (bestehender Wert; die UI liest den Live-Zustand aus dem Speicher, das Fenster betrifft nur die Dauerhaftigkeit), Fehler-Checkpoints und Statuswechsel sofort. Bekanntes Restrisiko: ein langer Einzelstream schreibt sein Item je Flush ganz neu (Gesamtvolumen trotzdem −19 % bis −33 % gegenüber der Vollserialisierung).

Coalescer: 50 ms Flush-Fenster pro Item, Writer bündelt ≤ 64 Upserts pro Transaktion, letzter Snapshot pro Key gewinnt. `runs.seat_states_json` hält nur noch Status, `event_id`, Offsets. Bei `finish_run` wird der Text als Event persistiert; `seat_items` des Runs bleiben (unbegrenzte Aufbewahrung), werden aber nicht mehr doppelt in `runs` gespeichert.

---

## Anhang C — Spec: Effects und Multi-Seat-Semantik

*Stand 4B (2026-12-07): umgesetzt in `concile/migrations_006_effects.py`, `concile/turns/effects.py`, `orchestrator_cancel.py` (Barriere), `orchestrator_lifecycle.py` (Start/Shutdown), `orchestrator_turns.py` (Claims), `event_log_runs.create_run` (Admission). Abweichungen vom ursprünglichen Entwurf sind je Abschnitt als* Abweichung *markiert.*

### C.1 Tabelle (Migration 006)

```sql
CREATE TABLE effects (
  effect_id TEXT PRIMARY KEY,
  room_id TEXT NOT NULL REFERENCES rooms(room_id) ON DELETE CASCADE,
  seat_handle TEXT,                                   -- Lane; NULL = raumweit
  kind TEXT NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL CHECK(status IN ('pending','running','done','failed','cancelled')),
  process_bound INTEGER NOT NULL CHECK(process_bound IN (0,1)),
  attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt >= 0),
  owner_id TEXT, created_at REAL NOT NULL, claimed_at REAL, finished_at REAL, error TEXT
);
CREATE INDEX idx_effects_claim ON effects(status, room_id, seat_handle, created_at);
CREATE INDEX idx_effects_owner ON effects(owner_id, status);
```

Statusmaschine in `ledger_common.ALLOWED_TRANSITIONS[effect]`: `pending → {running, cancelled}`, `running → {done, failed, cancelled, pending}` (`running → pending` nur für nicht-process-bound Effects eines gegangenen/herunterfahrenden Owners); terminal ist final.

Kinds (`turns/effects.KINDS`): `seat.turn.start` (process_bound = 1, Lane = Seat-Handle, `/btw`-Sidecar `<handle>+btw:<run_id>`), `room.autopilot` (process_bound = 1, Lane `#autopilot:<run_id>` des ersten Runs der Session), `room.delete` (process_bound = 0, raumweit).

*Abweichungen:* `ON DELETE CASCADE` an `rooms` (Effects samt Barriere verschwinden in derselben Transaktion wie der Raum, wie seine Runs); `finished_at`; Bereichs-Checks; zweiter Index für Owner-Tod/Shutdown/Recovery. Eine vorhandene Tabelle gleicher Form wird übernommen, eine fremde Form bricht die Migration ab. Nicht eingeführt (YAGNI, kein Aufrufer): `seat.turn.steer`/`seat.turn.interrupt` (Steer und Stop wirken nur auf einen laufenden process-bound Turn, den nur sein Owner-Prozess erreicht; sie bleiben direkte Aufrufe an den laufenden `seat.turn.start`), `room.cleanup` (Teil des `room.delete`-Plans), `seat.session.release` (Session-Leases gibt die Recovery frei).

### C.2 Claim-Regel

- **Lane-Effect** (Seat-Turn, Coordinator): wird direkt als `running` eingefügt — der Seat-Turn in der `BEGIN IMMEDIATE`-Transaktion, die die Seat-Lease `seat:<room>:<seat>` erwirbt (`SeatTurnClaim.claim(acquire)` → `acquire_seat_lease(..., guard=…)`, 4B-2: Claim und Lease committen oder verwerfen gemeinsam), ein `/btw`-Sidecar (ohne Seat-Lease) in einer eigenen, der Coordinator in der `create_run`-Transaktion — wenn der Raum keinen offenen raumweiten Effect hat (sonst `RoomDeletionRejected`, Seat endet `cancelled` mit `dispatch.app.room_deleting`) und dieselbe Lane keinen offenen Effect hat (sonst `EffectBusy`, eine `LeaseConflictError`). Ein eigener noch `running` Effect derselben Lane (Abschluss fehlgeschlagen) wird als `failed`/`stale_claim` abgeschlossen statt die Lane zu blockieren. *Abweichung:* keine `pending`-Warteschlange für Lanes — die prozesslokale Seat-Serialisierung bleibt, ein `pending`-Schritt kostete eine weitere Transaktion pro Turn.
- **Raumweit** (`room.delete`, Barriere): wird `pending` eingefügt (höchstens eine offene je Raum) und blockiert ab da jeden neuen Claim des Raums, auch von Peer-Prozessen und `create_run`. Claim atomar per `UPDATE … SET status='running' WHERE effect_id = (SELECT … AND NOT EXISTS running AND NOT EXISTS older pending) RETURNING` (SQLite ≥ 3.35).
- **Owner-Lebendigkeit:** über die Prozess-Lease `owner:<owner_id>` in `seat_leases` (TTL 45 s, erneuert vom Lease-Heartbeat, solange der Owner offene Effects hat). Tot = Lease fehlt/fremd, PID tot oder Lease abgelaufen (außer bei kürzlichem Host-Schlaf, `WALL_CLOCK.jumps_after`). Jeder Claim und jede Blocker-Abfrage erledigt zuerst die Effects toter Owner: process-bound → `cancelled` (`owner_gone`), sonst → besitzerloses `pending` (Replay durch den Effect-Worker).

### C.3 Runde, Autopilot-Session, Wellen

- Eine Nutzernachricht → ein Run (Runde) → je Ziel-Seat ein `seat.turn.start`-Effect (parallel, oder seriell verkettet bei `serial_writers`); der Claim läuft beim Seat-Start, der Abschluss (`done`/`failed`/`cancelled` aus dem Seat-Ergebnis) in der Lease-Freigabe-Transaktion des Seats (C.6).
- **Autopilot (sota-1.2, Delta §3 T-1):** Nutzernachricht → **Autopilot-Session** → Wellen. Der erste Run der Session claimt in seiner `create_run`-Transaktion den `room.autopilot`-Effect (Admission); jede Welle ist ein eigener Run mit eigenen Seat-Effects; eine Welle n+1 eines Seats startet, sobald dessen Lane frei ist, während andere Seats noch Welle n laufen (Claim pro `(room, seat)`). Die Session schließt den Coordinator-Effect beim Ende (`done`, bei Stop/Abbruch `cancelled`, bei Start-Fehler `failed`). *Präzisiert 4C-d:* eine Abbildung `turns/effects.autopilot_outcome` aus dem Stopp-Grund: Stop, Shutdown oder Ablösung durch eine neuere Session → `cancelled`; ein Seat-Fehler (`seat_error`, `seat_timeout`, `usage_limit`) → `failed` mit dem Stopp-Grund als `error`; Coordinator-Fehler (Start oder Schritt) → `failed`/`coordinator_error`; jedes andere Ende, auch die Andon-Stopps aus der Entscheidung der Session selbst (`max_rounds`, `need_human`, `stagnation`, Quorum, `auto_off`) → `done`.
- Rundenstatus bleibt abgeleitet (`running`, `completed`, `partial_error`, `cancelled`, `error`), unverändert.
- **Barriere `delete_room` als Plan** (`orchestrator_cancel.delete_room`): (1) Barriere einfügen (sonst `room_deleting`), (2) laufende Runs und Autopilot stoppen, (3) warten, bis lokale Executors, alle Seat-Effects aller Wellen, der Coordinator-Effect und Runs von Peer-Prozessen fertig sind, und die Barriere claimen, (4) Worktrees entfernen, Raum löschen (Cascade), Locks/Attachments aufräumen. Timeout (20 s) → Barriere `cancelled` (`lifted`), Raum bleibt, Fehler `room_delete_busy`. Steer/Cancel bleiben direkte Aufrufe (C.1).

### C.4 Recovery beim Start

1. `EventLog` öffnen: Migrationen; Runs toter PIDs werden wie bisher `interrupted`/`error` (Partial-Checkpoint bleibt). 2. `EffectStore.recover`: process-bound Effects toter Owner → `cancelled` (`owner_gone`), deren noch laufende Runs (Owner per Lease tot, PID wiederverwendet) → wie 1., Nicht-Goal-Leases des Owners (Seat, Workspace, Session) und seine Prozess-Lease frei; Zählung geloggt. 3. Nicht-process-bound → besitzerloses `pending`. Danach Interactions/Request-Journal/Goal-Reconcile wie bisher. 4. Effect-Worker starten: ein unterbrochenes `room.delete` wird vom nächsten Owner zu Ende geführt (*entschieden 2026-12-07, Koordinator:* der Nutzer hat die Löschung verlangt, die Runs waren bereits gestoppt und der Raum gesperrt; die Barriere wird nicht aufgehoben). 5. Scheduler starten (Aufrufer).

### C.5 Shutdown

Wie umgesetzt (`orchestrator_lifecycle` Docstring): 1. Admission schließen. 2. Scheduler stoppen. 3. Interactions verweigern, Runs und Autopilot-Sessions abbrechen. 4./5. begrenzte Wartezeiten, Pools `shutdown(cancel_futures=True)`. 5a. Effect-Worker stoppen (`join` 2 s), offene Effects dieses Owners deterministisch abschließen: process-bound → `cancelled` (`shutdown`), sonst → besitzerlos `pending` (Replay durch den nächsten Owner). 6. Coalescer flushen. 7. Sessions parallel schließen (`SessionPool.close_all`). 8. Heartbeat stoppen, Leases inkl. Prozess-Lease freigeben. 9. DB schließen.

### C.6 Budget

Ziel: pro Seat-Turn höchstens zwei zusätzliche kleine Transaktionen. *Gemessen (4B-2, `scripts/bench.py --ab` gegen `dcbc963`):* **0** zusätzliche Transaktionen je Seat-Turn — der Claim läuft in der Seat-Lease-Transaktion, der Abschluss in der Lease-Freigabe-Transaktion (`release_leases(fences, guard=…)`); ein `/btw`-Sidecar (keine Seat-Lease) kostet +1. Coordinator: Claim in der `create_run`-Transaktion, Abschluss +1 Transaktion je Autopilot-Session. Schreibtransaktionen 2 Seats 25, 4 Seats 46 (wie vor 4B), Autopilot 2×2 51 → 52; Overhead turn 2 Seats +6,6..7,1 %, 4 Seats −0,2..+0,4 %, Autopilot +6,3..6,4 % (zwei A/B-Läufe; Toleranz +10 %; 4B mit eigener Claim-Transaktion: +6,4..7,3 %).
