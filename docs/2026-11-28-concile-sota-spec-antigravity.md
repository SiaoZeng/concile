# Concile SOTA Specification (Antigravity / Neon Draft v1)

- **Stand:** 2026-11-28
- **Autor:** `@antigravity` (Gemini 4 Neon) — eigenständiger Spec-Entwurf für das gegenseitige Review mit `@codex` (GPT-6.2-Sol)
- **Ausgangsbasis:** Concile v0.4.1 (`pytest -q`: 39/39 Tests grün; Review-Befunde aus [2026-11-28-harness-slash-recovery-review.md](./2026-11-28-harness-slash-recovery-review.md) und paralleler Code-/Schema-/CLI-Prüfung)
- **Ziel-Workflow:** Spec-Review & Angleichung (max. 8 Diskussionsrunden) → Ableitung & Review des Implementierungsplans → Umsetzung durch Neon → Review durch Sol → Finales Review & Refactoring durch Opus 5.5 High Subagent → Abschlussreview durch Neon

---

## 1. Zielbild, Nicht-Ziele & Systeminvarianten

### 1.1 Zielbild
Concile wird von einem Multi-Provider-Chat-Frontend zu einem **crash-resilienten, protokoll-standardisierten Multi-Harness-Orchestrator (SOTA)** ausgebaut:
1. **Durable Execution & `/goal`-Wiederaufnahme (Option C — Hybrid 2-Tier-Supervisor):** Langlaufende Ziele überleben MCP-Host-Restarts, Browser-Reloads, Rate-Limits und Worker-Abstürze ohne Verlust von Session-Bindungen, Teilfortschritt oder doppelten Schreibaktionen.
2. **Ehrliche Basic- & Slash-Command-Parität:** Durchsetzbare Berechtigungen, bidirektionale Approvals/Rückfragen, klare Trennung zwischen *nativ*, *Concile-orchestriert*, *Prompt-Vorlage* und *Nur Native-UI*, echte Forks/Rewinds mit Scope-Transparenz, Live-Telemetrie und Datei-/Bild-Anhänge.
3. **Erweiterbarkeit über alle Harnesses:** Universeller **ACP-Adapter (Agent Client Protocol v1)** für `agy acp`, `opencode acp`, `hermes acp` u. a., plus dünne native Erweiterungen (`codex app-server`, `claude` CLI, `pi --mode rpc`).
4. **Alien-Science-Differenzierung:** *Evidence-Anchored Immortal Goals* (Workspace-Truth-Checkpoint + unabhängige Abnahme + nachvollziehbare Provider-Übergabe) und *Speculative Worktree Arena* (isolierte Git-Worktrees + Gegenbeleg-Review).

### 1.2 Nicht-Ziele
- Kein Ersatz für native Terminal-/Desktop-Einstellungsdialoge (`/login`, `/keybindings`, `/config` bleiben Links/Hinweise auf den nativen Client).
- Keine externen Python-Laufzeitabhängigkeiten im Server-Kern (weiterhin **Pure Python 3.9+ stdlib**).
- Kein automatischer Replay oder stilles Provider-Failover bei unklarem Schreibausgang nach einem Crash.

### 1.3 Harte Systeminvarianten
1. **Rückwärtskompatibilität:** Bestehende SQLite-Datenbanken (`~/.concile/concile.db`) migrieren idempotent und verlustfrei; bestehende MCP-Tools (`concile_open`, `concile_app_state`, `concile_app_catalog`, `concile_app_dispatch`) bleiben abwärtskompatibel.
2. **Fail-Closed Safety:** Unklare Schreibzustände, abgelaufene Approvals oder fehlende Rechte führen zu Pause/Abbruch mit Evidenz — niemals zu stillen Eskalationen oder doppelten Mutationen.
3. **Privilege Separation (Anti-Prompt-Injection):** Zitierte Peer-Nachrichten und Gruppen-Historie verbleiben strikt auf User-/Daten-Ebene und erhalten **niemals** System- oder Developer-Prompt-Autorität.
4. **Trilinguale Parität:** Alle nutzersichtbaren Status-, Fehler-, Slash- und UI-Texte unterstützen `en`, `zh-TW` und `de`.

---

## 2. Zielarchitektur: Option C — Hybrid 2-Tier-Supervisor (A + B)

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Host Surfaces (Thin Clients / MCP-App Proxies / Webview / Browser)      │
│  Antigravity MCP-stdio │ Codex MCP-stdio │ Claude Desktop │ Hermes Web  │
└───────────────┬────────────────┬─────────────────┬──────────────┬───────┘
                └────────────────┴────────┬────────┴──────────────┘
                                          ▼ (Loopback HTTP / UDS + Auth Token)
┌─────────────────────────────────────────────────────────────────────────┐
│ TIER 1 · Langlebiger lokaler Concile Worker Daemon (start_new_session)  │
│  • Besitzt laufende Adapter-Streams, Heartbeats & Cancellation          │
│  • Überlebt MCP-Host-Restarts & UI-Reconnects                           │
│  • Nutzt Provider-Daemons wo nativ vorhanden (z. B. codex daemon/proxy) │
└───────────────────────────────┬─────────────────────────────────────────┘
                                ▼ (BEGIN IMMEDIATE · WAL · Fencing Leases)
┌─────────────────────────────────────────────────────────────────────────┐
│ TIER 2 · Durable SQLite Execution Ledger (~/.concile/concile.db)        │
│  rooms │ events │ seat_sessions │ runs │ goals │ goal_attempts          │
│  seat_leases │ pending_interactions │ schedules │ request_dedup         │
└───────────────────────────────┬─────────────────────────────────────────┘
                                ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Harness Adapters & Workspace Isolation                                  │
│  Codex (app-server daemon/proxy) │ Claude (stream-json / --bg)          │
│  AGY (stream-json / acp)         │ Hermes (stream-json / acp)           │
│  Universal ACP (OpenCode, ...)   │ Pi (rpc)    │ Git Worktree Manager   │
└─────────────────────────────────────────────────────────────────────────┘
```

### 2.1 Tier 1 — Entkoppelter Concile-Worker & Provider-Daemons
1. **Worker-Entkopplung:**
   - Der lokale Concile-Worker startet eigenständig (`start_new_session=True`), verwaltet PID-/Version-Lockdatei (`~/.concile/worker.json`) und ein zufälliges Per-User-Auth-Token (`~/.concile/worker.token`, `0600`).
   - MCP-stdio-Server (`concile_server.py`) leiten `concile_open`, `concile_app_state`, `concile_app_catalog`, `concile_app_dispatch` transparent an den lokalen Worker weiter (bei Bedarf Auto-Start mit Lock, analog [plugins/hermes/__init__.py](../plugins/hermes/__init__.py)).
   - Ein `--standalone`-Flag (und Tests) erlauben weiterhin direkten In-Process-Betrieb.
   - Beendet ein MCP-Host seine stdio-Pipe, **läuft der Worker weiter** — laufende `/goal`-Turns werden nicht mehr durch `orch.close()` abgebrochen.
2. **Provider-native Daemon-Kopplung:**
   - **Codex (Referenzpfad):** Primär über `codex app-server daemon` + `codex app-server proxy` (mit Fallback auf verwalteten `codex app-server --stdio` nur wenn Daemon nicht verfügbar). Laufende Codex-Turns überleben dadurch sogar einen Concile-Worker-Neustart.
   - **Claude Code / Hermes / AGY:** Überleben MCP-Restarts durch den Concile-Worker; in P1 optional direkte Re-Attach-Kopplung an `claude --bg` (`claude agents --json`) und `agy acp` / `hermes serve`.

### 2.2 Tier 2 — Durable SQLite Execution Ledger (Schema-Erweiterung)

Alle neuen Tabellen werden idempotent in `concile/event_log.py` ergänzt:

| Tabelle | Schlüsselspalten | Zweck |
| --- | --- | --- |
| `goals` | `goal_id` PK, `room_id`, `seat_handle`, `provider`, `objective`, `acceptance_criteria`, `status`, `provider_goal_id`, `external_thread_id`, `budget_tokens`, `budget_usd`, `budget_seconds`, `used_tokens`, `used_usd`, `used_seconds`, `checkpoint_json`, `last_reconcile_json`, `created_at`, `updated_at`, `completed_at` | Persistenter Zielvertrag unabhängig von einzelnen Turns und Prozessneustarts; Gesamtbudget über Restarts hinweg |
| `goal_attempts` | `attempt_id` PK, `goal_id` FK, `run_id`, `seat_handle`, `external_thread_id`, `external_turn_id`, `status`, `interrupt_reason`, `workspace_anchor_before_json`, `workspace_anchor_after_json`, `partial_event_id`, `tokens_delta`, `cost_usd_delta`, `duration_ms`, `started_at`, `ended_at` | 1:n-Ausführungsversuche pro Ziel inkl. Vorher/Nachher-Workspace-Anchor und verknüpftem Teilfortschritt |
| `seat_leases` | `(room_id, seat_handle)` PK, `external_thread_id`, `owner_id`, `owner_pid`, `generation` INT, `run_id`, `acquired_at`, `heartbeat_at`, `expires_at` | Prozessübergreifende Ausführungsberechtigung mit monotoner `generation` (Fencing-Token) gegen gleichzeitiges `--resume` aus zwei Prozessen |
| `pending_interactions` | `interaction_id` PK, `room_id`, `run_id`, `goal_id`, `seat_handle`, `kind`, `provider_request_id`, `payload_json`, `scope_json`, `status`, `response_json`, `created_at`, `resolved_at`, `expires_at` | Bidirektionale Queue für Approvals (`approval`), Rückfragen (`user_input`), Rewind-Bestätigungen (`rewind_confirm`), Crash-Abgleich (`reconcile_confirm`) und Übergaben (`handover_confirm`) |
| `schedules` | `schedule_id` PK, `room_id`, `seat_handle`, `kind` (`once`\|`cron`), `expr`, `prompt`, `budget_json`, `status`, `next_run_at`, `last_run_id`, `created_at` | Persistente Einmal-Timer und wiederkehrende Aufgaben (`/schedule`) mit explizitem Budget und Stop-Möglichkeit |
| `request_dedup` | `client_request_id` PK, `room_id`, `action`, `result_json`, `created_at` | Idempotenz-Schutz gegen doppelte UI-Submits/Retries (TTL-bereinigt) |

Zusätzlich erhalten `rooms` die optionalen Spalten `parent_room_id`, `parent_event_seq` (Fork-Herkunft) und `worktree_enabled` (`INTEGER DEFAULT 0`), sowie `seat_sessions` die Spalten `parent_thread_id`, `worktree_path`, `last_usage_json`.

### 2.3 Goal-State-Machine & Fencing-Reconcile-Protokoll

#### Zustände von `goals.status`
`created` → `active` ⇄ `{paused, waiting_approval, waiting_input, usage_limited, budget_limited, blocked, needs_reconcile}` → `verifying` → `{completed, cancelled, failed}`

- **Zulässige Übergänge:**
  - `paused`, `budget_limited`, `blocked`, `needs_reconcile` bleiben **strikt gestoppt**, bis eine autorisierte Nutzeraktion erfolgt (`/goal resume`, Freigabe, Budget-Erhöhung oder `/goal clear`).
  - `usage_limited` darf nur innerhalb des verbliebenen Budgets und nach Reset-/Backoff-Signal automatisch fortgesetzt werden, sofern der letzte Turn-Status **nachweislich sauber** war.

#### Frühe Session-Persistenz & Cursor-Trennung
1. Jeder Adapter akzeptiert `on_session_bound(external_thread_id: str, transport: str)` und ruft ihn sofort auf, sobald die Provider-ID bekannt ist:
   - **Codex:** direkt nach `thread/start` / `thread/resume`, **zwingend vor** `thread/goal/set` und `turn/start`.
   - **AGY:** beim ersten `init`-/`step_update`-Event mit `conversation_id`.
   - **Claude:** beim ersten `system`-Event mit `session_id`.
   - **Hermes:** beim ersten `session_id`-Event.
2. `upsert_seat_session(..., external_thread_id=tid)` persistiert die ID sofort, **ohne** `last_projected_seq` vorzurücken. `last_projected_seq` bewegt sich erst nach bestätigtem Turn-Abschluss (oder bestätigter Zustellung).

#### Sicherung von Teilfortschritt bei Abbruch
- Vor jedem `finish_run` mit Fehler/Abbruch sowie in `reap_orphaned_runs()` gilt: Liegt nicht-leerer `partial_text` (oder `partial_thinking`) für einen nicht abgeschlossenen Seat vor, wird dieser als unveränderliches Checkpoint-Event in `events` gesichert (verknüpft in `goal_attempts.partial_event_id`), bevor `compact=True`-Polls ([concile_server.py](../concile_server.py#L318-L325)) die flüchtigen Run-Partials leeren.

#### Deterministisches 4-Stufen-Reconcile nach Unterbrechung
Eine abgelaufene DB-Lease oder ein Provider-Status `idle` **beweist niemals** einen sauberen Schreibausgang. Nach Worker-Neustart, Lease-Ablauf oder `/goal resume` läuft zwingend:

1. **Stufe 1 — Live-Probe beim Provider (Read-Only):**
   - Codex: `thread/read(includeTurns=True)` + `thread/goal/get`.
   - Claude: aktive Background-Prozesse (`claude agents --json`) + Session-Transkript.
   - AGY: `~/.gemini/antigravity-cli/brain/<cid>/.system_generated/logs/transcript.jsonl` + Tasks/PID.
   - Hermes: Session-Status/DB.
2. **Stufe 2 — Aktiv laufend?**
   - Meldet der Provider einen noch aktiven Turn/Prozess → **Re-Attach** (Event-Stream beobachten, neuen Lease übernehmen, **keinen** zweiten Turn starten).
3. **Stufe 3 — Eindeutig sauberer Haltepunkt?**
   - Letzter Turn hat bestätigten Endstatus (`completed`) ohne abgebrochenen Tool-Call und Goal ist `paused` / `usage_limited` / `active` (Zwischen-Turn) → Status `reconciled_clean`: Bei explizitem `/goal resume` wird dieselbe `goal_id` + `external_thread_id` fortgesetzt.
4. **Stufe 4 — Unklarer Schreibausgang / Crash mitten im Turn:**
   - Auch wenn der Provider mittlerweile `idle` meldet: Concile erhebt den **Workspace-Truth-Anchor** (Read-Only):
     - **In Git-Repos:** `git rev-parse HEAD`, `git status --porcelain`, SHA-256 über `git diff` + untracked File-Hashes.
     - **In Nicht-Git-Workspaces** (z. B. aktuelles Concile-Verzeichnis ohne `.git`): deterministisches Manifest (`rel_path`, `size`, `mtime_ns`, `sha256`) der im Attempt referenzierten/geänderten Dateien bzw. Workspace-Top-Level-Snapshot (begrenzt auf konfigurierbares Dateilimit).
   - Concile setzt Goal auf `needs_reconcile`, erzeugt eine `pending_interaction(kind="reconcile_confirm")` mit Provider-Status, Teiltext-Referenz, Vorher/Nachher-Workspace-Diff und bietet dem Nutzer 3 explizite Entscheidungen an: **Mit Checkpoint fortsetzen**, **Rollback/Verwerfen**, oder **An anderen Seat übergeben**.

---

## 3. Basic Features (P0 & P1 — Korrektheit, Sicherheit, Parität)

### 3.1 P0-Korrektheit in Adaptern & Orchestrator
1. **Ehrlicher Fehlerstatus in allen 4 Adaptern:**
   - Kein Adapter darf Fehler über `and not text` verschlucken ([codex_adapter.py](../concile/codex_adapter.py#L670-L671), [agy_adapter.py](../concile/agy_adapter.py#L780), [claude_adapter.py](../concile/claude_adapter.py#L408), [hermes_adapter.py](../concile/hermes_adapter.py#L394)).
   - **Codex:** `turn.status` aus `turn/completed` auswerten (`completed` vs. `failed` vs. `interrupted`); bei `failed`/`interrupted` oder `tracker.error` als Fehler/Abbruch zurückgeben, **inklusive** erhaltenem Teiltext!
   - **Gruppen-Run-Status:** [orchestrator.py](../concile/orchestrator.py#L828-L830) unterscheidet `completed` (alle ok), `partial_error` (mind. 1 ok, mind. 1 Fehler/Abbruch), `cancelled` (Stop), `error` (alle fehlgeschlagen).
2. **Codex Multi-Turn-Goal-Observer & Fallback-Sperre:**
   - Der Tracker wird bei aktivem Goal **nicht** nach dem ersten `turn/completed` abgebaut, sondern bleibt als `thread_id`-gebundener Goal-Observer aktiv und verarbeitet `turn/started`, `turn/completed`, `thread/goal/updated`, `thread/goal/cleared`, `thread/status/changed`, `item/plan/delta`, `turn/plan/updated`, `turn/diff/updated`, `thread/tokenUsage/updated`, `account/rateLimits/updated`.
   - `codex exec`-Fallback ([codex_adapter.py](../concile/codex_adapter.py#L903-L919)) darf **nur** bei Verbindungsfehler **vor** dem Absenden eines mutierenden RPC (`thread/goal/set`, `turn/start`, `review/start`) greifen — niemals nach Transport-Send.
3. **Codex `/compact`-Lifecycle:**
   - Nach `thread/compact/start` auf `item/completed` mit `item.type == "contextCompaction"` **und** den zugehörigen `turn/completed` warten (nicht das veraltete `thread/compacted` und nicht sofort nach RPC-ACK zurückkehren). Erst danach optionales `<fokus>`-Prompt starten.
4. **Gezieltes Live-Steering:**
   - Codex-Turn-Tracking nach `(room_id, seat_handle, run_id)` statt `room_id` indizieren. `steer_seat(room_id, seat_handle, text, expected_turn_id?)` adressiert eindeutig einen Seat.
5. **Durchsetzbare Permission-Mappings (Zero-Bypass-Policy):**

| Access Mode | Antigravity (`agy`) | Codex (`app-server`) | Claude Code (`claude`) | Hermes (`hermes`) |
| --- | --- | --- | --- | --- |
| `read-only` | `--mode plan` (ohne Skip-Permissions) | `sandbox: read-only`, `approvalPolicy: never` | `--permission-mode plan` (optional `--restricted`) | **Kein `--safe-mode`!** Durchsetzbare Read-Only-Policy (Schreib-/Shell-Toolsets gesperrt; User-Config, `AGENTS.md` & Memory bleiben aktiv) |
| `workspace-edit` | `--mode accept-edits` (+ `--sandbox` falls verfügbar), **ohne** `--dangerously-skip-permissions` | `sandbox: workspace-write`, `approvalPolicy: on-request` (über Approval-Bridge) | `--permission-mode acceptEdits`, `--permission-prompts host` (über Approval-Bridge; ohne Bridge `none`) | Workspace-Schreibmodus mit `--checkpoints` (kein blindes `--yolo` außerhalb `full-access`, Approval-Gate sofern unterstützt) |
| `full-access` / `turbo` | `--mode auto --dangerously-skip-permissions` (explizit als Risiko markiert) | `sandbox: danger-full-access`, `approvalPolicy: never` | `--permission-mode bypassPermissions --dangerously-skip-permissions` | `--yolo` (+ optional `--checkpoints`) |

6. **Kontext-Trennung für natives Claude `/goal` & Hermes `/goal`:**
   - **Claude Code:** Natives `-p "/goal <condition>"` nutzen; neuer Gruppenkontext wird **nicht** in `--append-system-prompt` geschoben (Anti-Prompt-Injection!) und **nicht** in die 4.000-Zeichen-Goal-Condition geklebt, sondern vorab als eigener User-Sync-Turn über `--input-format stream-json` (mit klar abgegrenztem `<quoted_group_history>`-Block) zugestellt. Concile schreibt das Gesamtbudget über `--resume`-Neustarts hinweg in `goals.used_*` fort.
   - **Hermes:** Vor Freischaltung von nativem `/goal` im Stream-JSON-Adapter einen lokalen Contract-Test fahren (`hermes chat --query-file - --format stream-json` vs. `session.control.read/update`); bis zur Verifikation als `concile`-orchestrierter oder `prompt_template`-Modus ehrlich ausweisen.

### 3.2 P1-Grundfunktionen (Interaktion, Streams, Sessions, Telemetrie, Anhänge)
1. **Bidirektionale Approval- & Rückfragen-Brücke:**
   - Verarbeitet Codex `ServerRequest` (`item/commandExecution/requestApproval`, `item/fileChange/requestApproval`, `item/permissions/requestApproval`, `item/tool/requestUserInput`, `mcpServer/elicitation/request`), ACP `session/request_permission` und Claude Permission-Prompts.
   - Persistiert jede Anfrage in `pending_interactions`, schaltet Seat-Status auf `waiting_approval` / `waiting_input`, rendert eine Inline-Entscheidungskarte (Aktion, betroffene Dateien/Befehle, Risiko-Scope, *Einmal erlauben / Für Session erlauben / Ablehnen* bzw. Antwortformular für `/grill-me`), und stellt die Antwort synchronisiert über alle Hosts zu. Timeout = Fail-Closed (Ablehnen).
2. **Warme Multi-Turn-Streams vs. Live-Steering:**
   - AGY (`--input-format stream-json --output-format stream-json`) und Claude (`--input-format stream-json --output-format stream-json`) halten warme Worker-Prozesse pro aktivem Seat-Lease für schnelle Folgeturns — unter strikter Beachtung der Google-Doku: nächster Prompt erst nach `result`, und AGY CLI-interne Kommandos (`/model`, `/usage`) werden als eigene `--print`-Aufrufe ausgeführt.
   - Die UI kennzeichnet pro laufendem Seat eindeutig: **Live-Steer** (In-Flight-Eingriff, z. B. Codex `turn/steer`) vs. **Nach Turn einreihen** (Queue).
3. **Echtes Session-Forking & Rewind mit Scope-Vorschau:**
   - `fork_room` / `/fork` forkt für jeden Seat mit aktiver `external_thread_id` nativ (`codex`: `thread/fork`, `claude`: `--fork-session`, `agy`: `/fork`, `opencode`/`pi`: `--fork`), speichert `parent_room_id`, `parent_event_seq`, `parent_thread_id` und behält den warmen Kontext.
   - `/rewind [n|event_id]` fragt vor Ausführung eine `rewind_confirm`-Interaktion mit explizitem Scope-Badge ab: **„Nur Chatverlauf“** (`codex thread/revert`, `agy /rewind`, Concile-Event-Branch) vs. **„Chat + Dateien im Workspace“** (`hermes /rollback` mit `--checkpoints`, Git-Revert).
4. **Einheitliche Telemetrie & Diff-Ansicht:**
   - Pro Seat-Karte & Raum-Header: Kontextfenster-Auslastung (`%`), Token-Aufschlüsselung (`input`, `output`, `thinking`, `cache_read`), kumulierte Kosten (`USD`), aktive Rate-Limit-Fenster (`account/rateLimits/read`), strukturierte Tool-Aufrufe, Subagent-Baum (`subagent_info`, Claude `--forward-subagent-text`) sowie ein klappbarer Live-Diff-Viewer (`turn/diff/updated` + Git-Diff).
5. **Multimodalität & Datei-Anhänge:**
   - Composer unterstützt Drag-and-Drop/Paste von Bildern und lokalen Dateien sowie `@file`-Autocomplete aus dem Workspace (`codex`: `fuzzyFileSearch` / lokaler Scanner). Gespeichert unter `~/.concile/attachments/<room_id>/` mit Größen-/Typ-Limits und nativer Zustellung (`thread/attachment/add`, Claude `--file`, Hermes `--image`, OpenCode `--file`, Pi `@file`).

---

## 4. Slash-Command-Parität & Dynamische Capability-Registry (B)

### 4.1 Typisierte Grammatik & Parsing (`concile/slash_commands.py`)
- Syntax: `[(@mention )+] /<command> [subcommand] [args]`
- **Exaktes `/goal`-Parsing (P0):**
  - `/goal` oder `/goal status` → `action="status"` (liest Status, mutiert nichts)
  - `/goal pause` → `action="pause"` (exakt ohne weitere Tokens oder mit optionalem `--reason`)
  - `/goal resume [goal_id]` → `action="resume"` (setzt bestehende `goal_id` nach Reconcile fort)
  - `/goal clear` → `action="clear"` (exakt; `/goal reset the flaky test` wird **nicht** als `clear` fehlinterpretiert!)
  - `/goal budget <spec>` → `action="budget"` (z. B. `tokens=200k usd=5 time=2h`)
  - `/goal -- <objective>` → `action="start"`, explizites Escape für Zieltexte, die mit einem Schlüsselwort beginnen
  - `/goal <objective>` → `action="start"`, sofern das erste Token kein reserviertes Subcommand ist (bei Kollision ohne `--` liefert Concile eine klare Rückfrage/Hinweis statt stillschweigend ein Ziel zu überschreiben).
- **Adressierung:** Raumweite Kommandos (`/stop`, `/discuss`, `/diff`, `/worktree`) wirken ohne `@mention` auf den Raum; mit `@seat` gezielt auf den Seat. Bei Mehrfachzielen validiert Concile vor Ausführung die Fähigkeiten jedes adressierten Seats und warnt transparent bei gemischter Unterstützung.

### 4.2 Deklarativer Capability-Vertrag (4 Ausführungsarten)
Jeder Befehl im Katalog (`concile_app_catalog`) trägt pro Provider/Seat:
- `mode`: `"native"` | `"concile"` | `"prompt_template"` | `"native_ui_only"`
- `origin`: `"concile_core"` | `"provider_rpc"` | `"acp"` | `"workspace_skill"` | `"provider_skill"`
- `min_version`: z. B. `codex >= 0.171.0`, `claude >= 2.1.239`, `agy >= 1.5.18`
- `requires_access`: `"read-only"` | `"workspace-edit"` | `"full-access"`
- `mutates_workspace`: `bool`

### 4.3 SOTA Slash-Command-Matrix

| Kategorie | Befehle | Ausführung & Provider-Mapping |
| --- | --- | --- |
| **Goal-Lifecycle** | `/goal`, `/goal status`, `/goal pause`, `/goal resume`, `/goal clear`, `/goal budget`, `/goal -- <text>` | **Codex:** `thread/goal/set\|get\|clear` + Multi-Turn-Observer · **Claude:** natives `-p "/goal"` + `--resume` · **AGY:** natives `/goal` + Brain-Monitor · **Hermes:** nach lokalem Contract-Test nativ, sonst Concile-Loop · **Alle:** gemeinsames SQLite-Ledger |
| **Session & Context** | `/fork` (`/branch`), `/rewind` (`/undo`), `/clear` (`/new`), `/compact [fokus]`, `/btw <frage>` | Natives Fork/Rewind (mit Scope-Vorschau); `/compact` wartet bei Codex auf `contextCompaction`+Turn; `/btw` startet flüchtige Side-Query ohne Unterbrechung eines aktiven Turns |
| **Steuerung & Automation** | `/steer [@seat] <text>`, `/schedule <wann> <task>`, `/browser <task>`, `/review [target]`, `/stop [@seat]` | `/steer` live bei Codex, sonst Queue; `/schedule` via Concile-`schedules` + AGY `/schedule`/Hermes `cron`; `/browser` via AGY Browser-Subagent / Claude `--chrome` / Hermes `browser`; `/review` mit `uncommitted`, `branch:<name>`, `commit:<sha>`, `ultrareview` |
| **Workspace & Runtime** | `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir <pfad>`, `/worktree [on\|off\|status\|merge\|prune]`, `/model`, `/effort`, `/mode` | Concile-Orchestrierung + native Adapter-Flags (`--add-dir`, `--worktree`, `account/rateLimits/read`, `turn/diff/updated`, Subagent-/Task-Panel) |
| **Planung & Multi-Agent** | `/plan`, `/grill-me`, `/boost`, `/teamwork`, `/swarm`, `/learn`, `/discuss`, `/research`, `/brainstorm`, `/alien-science` | `/plan` schaltet unterstützte Seats tatsächlich in Plan-Modus; `/grill-me` nutzt `requestUserInput`-Bridge; `/research`, `/review`, `/brainstorm`, `/alien-science` als wiederaufnehmbare strukturierte Concile-Workflows |
| **Dynamische Discovery** | `/skills`, `/agents`, `/mcp`, `/hooks`, `/<skill-name>` | Dynamisch aus ACP `available_commands_update`, Codex `skills/list`, `agy agents`, Workspace-`.agents/skills`, `.claude/skills`, `.codex/skills`, `~/.hermes/skills` |
| **Native-UI-Only** | `/login`, `/logout`, `/keybindings`, `/config` | Transparent als `native_ui_only` markiert mit konkretem CLI-/Desktop-Hinweis statt fehlerhaftem Headless-Aufruf |

---

## 5. Extended Features & Universal Harness Layer (C)

### 5.1 Universal ACP-Adapter & neue Harnesses
1. **`concile/acp_adapter.py` (Agent Client Protocol v1):**
   - Persistenter JSON-RPC-2.0-Client über stdio mit `initialize`, Capability-Negotiation (`loadSession`, `resume`, `list`), `session/new`, `session/load`, `session/prompt`, `session/cancel`, bidirektionalem `session/request_permission` (direkt an `pending_interactions`), strukturierten Tool-/Diff-Updates und dynamischem `available_commands_update`.
   - **Zwei verpflichtende Konformitäts-Harnesses in P1:** `agy acp` und `opencode acp` (beide lokal vorhanden und ACP-v1-fähig). Danach Erweiterung auf `hermes acp` und beliebige konfigurierbare ACP-Registry-Einträge (z. B. Cursor ACP, Gemini CLI ACP).
2. **`concile/pi_adapter.py` (Pi RPC):**
   - Integration des lokal installierten `pi` via `pi --mode rpc`, inklusive `--tools` (echtes Read-Only via `--tools read,grep,find,ls`), `--thinking`, `--session`, `--fork` und `@file`-Anhänge.
3. **Koexistenz Native + ACP:**
   - Adapter deklarieren einheitlich ein `ProviderCapabilities`-Objekt. Wo native Protokolle mächtiger sind (`codex app-server` für `thread/goal/*`, `review/start`, `turn/steer`; `claude` für `-p /goal` & `--bg`), bleiben sie erste Wahl und teilen sich denselben Supervisor-, Ledger- und UI-Vertrag.

### 5.2 Git-Worktree-Isolation pro schreibendem Seat
- **Aktivierung:** Automatisch vorschlagen/aktivieren bei ≥2 parallelen Writer-Seats in einem Git-Repo oder explizit via `/worktree on` / Raum-Setting.
- **Verwaltung (`concile/worktree_manager.py`):**
  - Erstellt pro Writer-Seat einen isolierten Branch + Worktree unter `~/.concile/worktrees/<room_id>/<seat_handle>/` (nutzt native `--worktree`-Flags oder verwaltet `git worktree add` zentral mit einheitlichem Lifecycle).
  - *Nicht-Git-Guard:* Ohne `.git` bleibt Worktree-Modus deaktiviert; Concile schaltet sicher auf „Parallele Read-Only-Proposals + 1 expliziter Writer“ zurück.
  - *Dependency-Cache & Cleanup:* Optionales Symlinking/Teilen großer Read-Only-Caches (konfigurierbar) und automatische Anzeige verwaister Worktrees (`/worktree prune`).
- **Integration im UI:** Im Split-Layout zeigt jede Seat-Karte Diff-Stat (`+X/-Y`), Test-Badge, Diff-Vorschau und **„Patch übernehmen (mit Bestätigung)“**.

### 5.3 Strukturierte Multi-Agent-Workflows & Semantischer Dissens
- **Workflow-Engine:** `/research`, `/review`, `/brainstorm` und `/alien-science` laufen als mehrphasige, über `goals`/`goal_attempts` wiederaufnehmbare Pipelines mit expliziten Evidenz-Feldern.
- **Structured Output (`--json-schema` / `outputSchema`):** Wo der Provider strukturierte Ausgabe unterstützt (AGY, Claude, Codex), liefern Review-/Synthese-Schritte maschinenlesbare Befunde (`verdict`, `claims`, `evidence_refs`, `counterexamples`, `open_risks`).
- **Echte Dissens- & Entscheidungs-UI:** Ersetzt die reine Regex-Heuristik in [orchestrator.py](../concile/orchestrator.py#L36-L43) durch strukturierte Konflikt-Karten (mit beibehaltenem Dissens) und exponiert das bereits im Backend vorhandene `record_decision` direkt als Button an Antworten/Dissens-Bannern.

---

## 6. Alien-Science-Mechanismen als prüfbare System-Features

Aus der qualitativen `atomize → ideation → reframe`-Synthese (Neuheit ungeprüft; keine erfundenen numerischen Modell-Scores) werden alle 6 kanonischen Atome (`A001` Durable WAL, `A002` Speculative Worktree-Branching, `A003` Cross-Harness Adversarial Stop-Hook, `A004` Capability-Negotiated ACP Bridge, `A005` Workspace-Truth Re-Anchoring, `A006` Detached Daemon Lease & Steering) in **eine Kontroll-Basis** und **zwei falsifizierbare Produkt-Hypothesen** überführt:

1. **Kontroll-Basis (`A001 + A004 + A006`):** Entkoppelter Worker + SQLite-Ledger + Capability-/ACP-Schicht (P0-B / P1).
2. **Produkt-Feature 1 — Evidence-Anchored Immortal Goals & Nachvollziehbare Provider-Übergabe (`A001 + A003 + A005`):**
   - *Mechanismus:* Nach jeder Unterbrechung verankert Concile den Zustand an der physischen Workspace-Wahrheit (Git-Diff oder Non-Git-Manifest) + Provider-History + letzten Testbelegen. Optional prüft vor dem Übergang nach `completed` ein **unabhängiger Verifier-Seat** (mit eigenem Budget-Cap) den Zielvertrag gegen reale Befehls-/Diff-Belege. Bei Quota-Erschöpfung oder Nutzerentscheidung erlaubt Concile eine **explizit bestätigte Provider-Übergabe** (`handover_confirm`: Zielvertrag, offener Arbeitsschritt, Diff-Referenz, belegte Tests, Restbudget, erneute Rechteprüfung — getrennte Identitäten für Gruppen-Ziel und native Session).
   - *Falsifizierbare Hypothese (H1):* In Crash-Tests (Abbruch nach Dateimutierung vor Ergebnis-Empfang) reduziert dieser Mechanismus doppelte Datei-/Tool-Mutationen auf **0** gegenüber reinem Chat-Replay bei höchstens 1 expliziter Nutzerbestätigung.
3. **Produkt-Feature 2 — Speculative Worktree Arena mit Gegenbeleg-Review (`A002 + A003 + A006`):**
   - *Mechanismus:* Zwei parallele Writer-Seats implementieren Alternativen in isolierten Git-Worktrees unter entkoppelter Laufzeit mit Live-Steering; ein dritter unabhängiger Review-Seat sucht gezielt **reproduzierbare Gegenbeispiele** (Edge-Cases, fehlende Tests, Regressionen) pro Worktree und protokolliert begründeten Dissens.
   - *Falsifizierbare Hypothese (H2):* Bei vergleichbarem Token-Budget findet die Worktree-Arena + Gegenbeleg-Review auf denselben Aufgaben mehr reproduzierbare Defekte/Gegenbeispiele als eine freie `/discuss`-Runde.

---

## 7. Phasenmodell & Verifikations-/Abnahmekriterien

### 7.1 Verbindliche Ausbauphasen
- **P0-A (Korrektheit & Safety-Sofortfixes):** Typisierter `/goal`-Parser, Permission-Fixes (Hermes/AGY/Claude), Entkopplung Fehlerstatus vs. Teiltext in allen 4 Adaptern, Partial-Checkpoint vor `compact=True`-Purge, Codex `contextCompaction`+Turn-Abschluss, Seat-spezifisches Steering, Gruppen-Run-Status (`partial_error`).
- **P0-B (Option C Referenzpfad — Codex `/goal` End-to-End):** SQLite-Ledger (`goals`, `goal_attempts`, `seat_leases`, `request_dedup`), `on_session_bound` vor `thread/goal/set`, Detached Concile-Worker + `codex app-server daemon/proxy`, Codex Multi-Turn-Observer, Fallback-Sperre nach Transport-Send, 4-Stufen-Reconcile (Git + Non-Git-Anchor) inkl. Pause/Resume/Status/Clear.
- **P1 (Harness- & Slash-Parität + ACP):** Bidirektionale `pending_interactions` (Approvals & `requestUserInput`), Claude natives `-p "/goal"` mit sauberem User-Context-Sync & Gesamtbudget, AGY-/Hermes-`/goal`-Verifikation, dynamische Capability-Slash-Registry, Rewind mit Scope-Vorschau, echtes Session-Forking, Telemetrie/Diffs/Anhänge, **Universal ACP-Adapter** (`agy acp` + `opencode acp`, danach `hermes acp`) & `pi --mode rpc`.
- **P2 (Alien-Science SOTA-Workflows):** Git-Worktree-Isolation pro Writer-Seat, Cross-Harness-Verifier-Stop-Hook, nachvollziehbare Provider-Übergabe, strukturierte Workflows (`/research`, `/review`, `/brainstorm`, `/alien-science`), A/B-Evaluation von H1 & H2 gegen Baseline.

### 7.2 Messbare Abnahmekriterien (Definition of Done)
1. **Unit- & Contract-Suite (CI-tauglich):** Bestehende 39 Tests bleiben grün; neue Tests decken alle P0-A/P0-B-Verträge ab (Parser-Edge-Cases, Permission-CLI-Flags, Partial-Error-Maskierung, `contextCompaction`-Wait, Cross-Process-Lease mit 2 Orchestratoren, `request_id`-Dedup, Non-Git-Anchor).
2. **5 verpflichtende Ausfall-Szenarien (automatisiert reproduzierbar):**
   - *Szenario A:* MCP-Host-Neustart bei laufendem Concile-Worker → Client re-attached an den laufenden Turn ohne Abbruch.
   - *Szenario B:* Worker-Kill **vor erstem Text-Delta** → `external_thread_id` bereits persistiert, sauberer Reconcile.
   - *Szenario C:* Worker-Kill **nach Dateimutierung vor Ergebnis-Empfang** → Status `needs_reconcile`, **0** automatische Replays, sichtbarer Teiltext + Workspace-Diff-Beleg.
   - *Szenario D:* Ausfall **zwischen Turn 1 und Turn 2** eines mehrstufigen Codex-Goals → Re-Attach/Resume behält dieselbe `goal_id`.
   - *Szenario E:* Zweiter Host sendet zeitgleich Nachricht an denselben Seat → DB-Lease serialisiert sauber ohne Session-Korruption.
3. **Echte Provider-Neustart-Proben:** Pro freigegebenem Provider (`codex`, `claude`, `agy`, `hermes`, `opencode`, `pi`) ein authentifizierter Start → Pause/Abbruch → Reconcile/Resume-Test in einem isolierten Temp-Workspace mit dokumentierter Mindestversion.

---

## 8. Offene Punkte für das Spec-Review mit `@codex`

1. **Worker-Transport (Tier 1):** Einheitlicher Unix-Domain-Socket (`~/.concile/worker.sock`, `0600`) für MCP-Proxies + Loopback-HTTP für Webview/Browser — oder ausschließlich Loopback-HTTP + Bearer-Token (einfacher & bereits in `concile_server.py` vorhanden)?
2. **Default-Access-Mode für neue Räume:** Wechsel von `full-access` ([event_log.py](../concile/event_log.py#L190)) auf `workspace-edit` ab Fertigstellung der Approval-Bridge (P1), oder bereits früher / als User-Setting?
3. **Event-Kind für Partial-Checkpoints:** Neues `VALID_EVENT_KINDS`-Mitglied `partial_checkpoint` (sauberer, aber ältere UI-Bundles müssen es rendern können) vs. `system_note` mit `metadata.checkpoint = true` (100% abwärtskompatibel)?
4. **P1-Reihenfolge:** Erst **Approvals + Capability-Registry + ACP (`agy acp` + `opencode acp`)**, oder **Worktree-Isolation** direkt parallel zu P1?
