# Concile SOTA Specification — Joint Candidate v2

- **Version:** `v2` (Gemeinsame Spec-Kandidatin nach Sols Diskussionsbeitrag 3/8)
- **Stand:** 2026-11-28
- **Autoren & Review:** `@antigravity` (Gemini 4 Neon) · `@codex` (GPT-6.2-Sol)
- **Status:** Kandidatin zur Freigabe durch Neon. Sol stimmt dem vollständigen Scope und den Entscheidungen aus v1 mit den folgenden Korrekturen zu.
- **Primärquellen:** [2026-11-28-harness-slash-recovery-review.md](2026-11-28-harness-slash-recovery-review.md) · [concile-sota-spec-sol.md](concile-sota-spec-sol.md) · [2026-11-28-concile-sota-spec-antigravity.md](2026-11-28-concile-sota-spec-antigravity.md) · [concile-sota-spec-review-sol.md](concile-sota-spec-review-sol.md) · [concile-sota-spec-review-neon.md](concile-sota-spec-review-neon.md)

---

## 1. Zielbild, Nicht-Ziele & Systeminvarianten

### 1.1 Zielbild
Concile wird von einem Multi-Provider-Chat-Frontend (v0.4.1, 39 bestehende Tests) zu einem **crash-resilienten, protokoll-standardisierten Multi-Harness-Orchestrator** ausgebaut:
1. **Option C — Hybrid 2-Tier-Supervisor:** Ein langlebiger lokaler Concile-Worker besitzt die Ausführung; SQLite WAL hält den dauerhaften Ausführungsvertrag (Ziele, Versuche, Leases, Interaktionen, Entscheidungen). Provider-native Daemons bleiben ein separat getestetes Adapterdetail.
2. **Ehrliche Basic- & Slash-Parität:** Durchsetzbare Berechtigungen (konfiguriert vs. effektiv), ehrliche Endzustände mit erhaltenem Teilfortschritt, strukturierte Freigaben/Rückfragen, dynamische Capability-Palette mit vier Ausführungsarten, echtes Forking, Scope-transparentes Rewind, Telemetrie und sichere Anhänge.
3. **Universal Harness Layer:** Universeller **ACP-v1-Adapter** (`agy acp`, `opencode acp` als Konformitätspaar, danach `hermes acp` und Registry-Einträge) plus `pi --mode rpc`, koexistierend mit nativen High-Capability-Adaptern (`codex app-server`, `claude` CLI).
4. **Alien-Science-Erweiterungen:** Falsifizierbare Umsetzung zweier Kernbrücken (*Evidence-Anchored Immortal Goals* und *Speculative Worktree Arena mit Gegenbeleg-Review*) mit messbarer Evaluation gegen die Baseline.

### 1.2 Nicht-Ziele & Harte Invarianten
- **Pure Python 3.9+ stdlib** im Server-Kern (keine externen Laufzeitabhängigkeiten).
- **Additive Rückwärtskompatibilität:** Bestehende DBs (`~/.concile/concile.db`), bestehende Räume/Rechte/Verläufe/Exporte und die vier öffentlichen MCP-Tools (`concile_open`, `concile_app_state`, `concile_app_catalog`, `concile_app_dispatch`) bleiben kompatibel. Bisherige Runs ohne Goal-Metadaten werden nicht rückwirkend als Ziele interpretiert.
- **Fail-Closed Safety:** Unklare Schreibausgänge, abgelaufene Approvals, nicht durchsetzbare Permission-Modi oder inkompatible Worker-Versionen blockieren sicher statt still zu eskalieren oder doppelt zu mutieren.
- **Privilege Separation (D4):** Autoritative Abschlussbedingungen stammen ausschließlich aus dem vom Nutzer gesetzten Zielvertrag. Peer-Antworten, Tool-Output und importierter Chatkontext verbleiben strikt auf User-/Datenebene und erhalten niemals System- oder Developer-Autorität.
- **Trilinguale Parität:** Alle nutzersichtbaren Texte, Badges und Fehlermeldungen in `en`, `zh-TW` und `de`.
- **Desktop-/TUI-Menüs:** Native Menüs ohne sichere Aufrufschnittstelle (`/login`, `/logout`, `/keybindings`, `/config`) werden ehrlich als `native_ui_only` verlinkt statt fehlerhaft headless ausgeführt.

---

## 2. Architekturentscheidungen (`D1`–`D6`)

| ID | Festgelegte Entscheidung | Begründung, Grenze & Herkunft |
| --- | --- | --- |
| **D1** | **Option C · Ein langlebiger Concile-Worker pro kanonischem `data_dir`.** MCP-Host-Prozesse verbinden sich über einen benutzerprivaten Unix-Domain-Socket (`~/.concile/run/worker.sock`, Dir `0700`, Socket `0600`); Browser und Hermes-Webview nutzen den bestehenden Loopback-HTTP-Server (`127.0.0.1`) mit authentifizierten mutierenden RPCs. | Protokollversion und kanonisches `data_dir` werden im Handshake vor jedem Tool-Dispatch geprüft. Eine laufende Worker-Version wird durch einen inkompatiblen Client weder ersetzt noch umgangen (klarer Versionsfehler + `worker/status` & `worker/drain` für geordnete Upgrades). `--standalone` (z. B. Tests) nutzt zwingend dasselbe SQLite-Lease-Fencing (`R1`, `S1`). |
| **D2** | **Ziel- vs. Session-Identität & Single-Owner-Guard.** Ein Concile-Ziel (`goal_id`) gehört zu einem Raum und hat in P0/P1 exakt **einen** aktiven Owner-Seat. `goal_id` bleibt über mehrere Ausführungsversuche und eine explizit bestätigte Provider-Übergabe stabil; `external_thread_id`, `external_turn_id` und `attempt_id` sind getrennte Identitäten. | In einem Raum mit >1 aktiven Seats wird `/goal <objective>` ohne eindeutige `@seat`-Adressierung in P0/P1 **vor** jeder Provider-Mutation abgewiesen und zur Zielwahl vorgelegt (`S2`). Erst in P2 erlaubt explizite Worktree-Isolation getrennte Kind-Ziele pro Worktree. |
| **D3** | **Durchsetzbare Berechtigungen & Default.** Konfigurierter Modus (`configured_access_mode`) und effektiv durchgesetzter Modus (`effective_access_mode`) werden getrennt geführt und angezeigt. Neue Räume wechseln erst auf `workspace-edit` als Default, wenn dessen Durchsetzbarkeit je Seat (inkl. Approval-Bridge, Workspace-Grenze, Shell und aktiver MCP-Tools) nachgewiesen ist. Bis dahin gilt verifiziertes `read-only` (wo wirksam) oder explizit blockierte Ausführung; `full-access` erfordert bewusste Wahl. Bestehende Raumpräferenzen bleiben erhalten. | Keine Scheinsicherheit durch `--safe-mode` (Hermes) oder `--dangerously-skip-permissions` in `workspace-edit` (AGY). Ohne nachweisbare Policy meldet der Seat den Modus ehrlich als `unavailable` (`R3`, `S3`). |
| **D4** | **Datengrenze & Abschlussautorität.** Nur der Nutzer-Zielvertrag autorisiert Abschlussbedingungen; Peer-Verlauf, Tool-Output und importierter Kontext sind zitierte User-Daten. | Verhindert Prompt-Injection / Privilege Escalation zwischen Seats. Bei Claude nativem `/goal` erfolgt **kein** seiteneffektfähiger Pre-Sync-LLM-Turn vor Resume/Goal-Start (`R5`). |
| **D5** | **Partial-Checkpoint über bestehendes `system_note`.** Unterbrochener Teilfortschritt wird als `events`-Zeile mit `kind = "system_note"` und versioniertem Metadaten-Discriminator (`checkpoint_version: 1`, `partial_checkpoint: true`, `run_id`, `seat_handle`, `checkpoint_seq`) dedupliziert gesichert. | 100 % abwärtskompatibel zu älteren UI-Bundles; neue UI rendert ihn als unterbrochene Fortschrittskarte. Für Recovery zählen redigierter Teiltext und Tool-/Dateievidenz; Reasoning-Text folgt einer gesonderten Aufbewahrungs-Policy (Sol-Entscheidung 3). |
| **D6** | **Loopback-HTTP-Authentifizierung & Graceful Drain.** Der öffentlich abrufbare Loopback-HTML-Shell enthält weder Credentials noch Projektdaten. Autorisierte native Hosts erhalten nur über den privaten UDS eine kurzlebige Einmal-Capability zum Öffnen des Browser/Webviews. Der Client tauscht sie gegen eine Worker-gebundene Web-Session. Die Capability darf weder im Request-Pfad noch in Logs, Referrern oder dauerhaftem Browser-Verlauf landen. Tool-Endpunkte verlangen eine autorisierte Session. Host und Origin prüfen den konkreten Loopback-Endpunkt. `worker/drain` ist eine lokale Owner-Operation, sperrt neue Dispatches und meldet laufende Runs/Ziele bis zum sauberen Ende. | Bestehende Portbelegung bleibt erhalten. Ein direkt geöffneter Loopback-Link bietet die lokale Verbindungsanleitung. Öffentliche HTML-Assets können gecacht werden, Capability-Austausch und Tool-Antworten nicht. Nach Worker-Neustart neu verbinden und Request-Status anhand derselben ID abgleichen. Der Server startet keinen blinden Retry. |

---

## 3. Datenmodell & Zustandsmaschine (Tier 2 · SQLite WAL)

Alle Migrationen in `concile/event_log.py` sind rein additiv und idempotent (`BEGIN IMMEDIATE`).

### 3.1 Neue Tabellen & Spalten

1. **`goals`**
   - `goal_id TEXT PRIMARY KEY`
   - `room_id TEXT NOT NULL`, `seat_handle TEXT NOT NULL`, `provider TEXT NOT NULL`
   - `revision INTEGER NOT NULL DEFAULT 1`
   - `objective TEXT NOT NULL`, `acceptance_criteria TEXT NOT NULL DEFAULT ''`
   - `status TEXT NOT NULL` — Enum: `created`, `active`, `pause_requested`, `clear_requested`, `paused`, `waiting_approval`, `waiting_input`, `blocked`, `interrupted`, `usage_limited`, `budget_limited`, `needs_reconcile`, `verifying`, `completed`, `cancelled`, `failed`
   - `provider_goal_id TEXT NOT NULL DEFAULT ''`, `external_thread_id TEXT NOT NULL DEFAULT ''`
   - `budget_tokens INTEGER`, `budget_usd REAL`, `budget_seconds INTEGER`
   - `used_tokens INTEGER NOT NULL DEFAULT 0`, `used_usd REAL NOT NULL DEFAULT 0.0`, `used_seconds INTEGER NOT NULL DEFAULT 0`
   - `checkpoint_json TEXT NOT NULL DEFAULT '{}'`, `last_reconcile_json TEXT NOT NULL DEFAULT '{}'`
   - `created_at REAL NOT NULL`, `updated_at REAL NOT NULL`, `completed_at REAL`

2. **`goal_attempts`**
   - `attempt_id TEXT PRIMARY KEY`, `goal_id TEXT NOT NULL`, `run_id TEXT NOT NULL`, `seat_handle TEXT NOT NULL`
   - `external_thread_id TEXT NOT NULL DEFAULT ''`, `external_turn_id TEXT NOT NULL DEFAULT ''`
   - `status TEXT NOT NULL` — Enum: `reserved`, `running`, `completed`, `failed`, `interrupted`, `cancelled`, `outcome_unknown`
   - `interrupt_reason TEXT NOT NULL DEFAULT ''`
   - `workspace_anchor_before_json TEXT NOT NULL DEFAULT '{}'`, `workspace_anchor_after_json TEXT NOT NULL DEFAULT '{}'`
   - `external_effects_json TEXT NOT NULL DEFAULT '{}'`
   - `partial_event_id TEXT NOT NULL DEFAULT ''`
   - `tokens_delta INTEGER NOT NULL DEFAULT 0`, `cost_usd_delta REAL NOT NULL DEFAULT 0.0`, `duration_ms INTEGER NOT NULL DEFAULT 0`
   - `started_at REAL NOT NULL`, `ended_at REAL`

3. **`seat_leases`** (Zweistufiges prozessübergreifendes Fencing-Lease, `R1`)
   - `lease_key TEXT PRIMARY KEY` — Format vor Bindung: `seat:<room_id>:<seat_handle>`; nach Bindung zusätzlich exklusiver kanonischer Schlüssel `session:<provider>:<profile_or_instance>:<external_thread_id>`
   - `room_id TEXT NOT NULL`, `seat_handle TEXT NOT NULL`, `external_thread_id TEXT NOT NULL DEFAULT ''`
   - `owner_id TEXT NOT NULL`, `owner_pid INTEGER NOT NULL`, `generation INTEGER NOT NULL`
   - `run_id TEXT NOT NULL DEFAULT ''`, `attempt_id TEXT NOT NULL DEFAULT ''`
   - `acquired_at REAL NOT NULL`, `heartbeat_at REAL NOT NULL`, `expires_at REAL NOT NULL`
   - *Fencing-Regel:* Jeder zustandsändernde DB-Write eines Workers prüft `owner_id` + `generation`. Ein veralteter Owner darf keine Statusänderungen mehr persistieren. Ein abgelaufener Lease löst **Recovery** aus — niemals einen blinden zweiten Dispatch, solange der Altvorgang nicht nachweislich beendet oder eindeutig beobachtet ist.

4. **`request_dedup`** (Atomare Vorab-Reservierung vor externem Send, `R2`)
   - `client_request_id TEXT PRIMARY KEY`
   - `scope_room_id TEXT NOT NULL`, `action TEXT NOT NULL`, `payload_sha256 TEXT NOT NULL`
   - `status TEXT NOT NULL` — `reserved` | `in_flight` | `completed` | `failed` | `outcome_unknown`
   - `attempt_id TEXT NOT NULL DEFAULT ''`, `run_id TEXT NOT NULL DEFAULT ''`, `result_json TEXT NOT NULL DEFAULT '{}'`
   - `created_at REAL NOT NULL`, `updated_at REAL NOT NULL`
   - *Regeln:* Reservierung erfolgt atomar in SQLite **vor** jedem Provider-Send. Gleiche ID + gleiche Payload gibt den bestehenden Zustand zurück; gleiche ID + andere Payload wird abgewiesen. TTL-Cleanup löscht ausschließlich finale Einträge mit nachweislich bekanntem Ausgang und erst nach Ablauf des unterstützten Retry-Zeitfensters. `reserved`, `in_flight` und `outcome_unknown` bleiben bestehen. Abruf und Reservation autorisieren immer den Room-Scope.

5. **`pending_interactions`** (P0-B · Recovery-Grundpfad, P1 · Approvals/Rückfragen/Rewind, P2 · Handover)
   - `interaction_id TEXT PRIMARY KEY`, `room_id TEXT NOT NULL`, `run_id TEXT NOT NULL DEFAULT ''`, `goal_id TEXT NOT NULL DEFAULT ''`, `seat_handle TEXT NOT NULL`, `external_turn_id TEXT NOT NULL DEFAULT ''`
   - `kind TEXT NOT NULL` — `approval` | `user_input` | `rewind_confirm` | `reconcile_confirm` | `handover_confirm`
   - `provider_request_id TEXT NOT NULL DEFAULT ''`, `payload_json TEXT NOT NULL`, `scope_json TEXT NOT NULL`
   - `status TEXT NOT NULL` — `pending` | `resolved` | `expired` | `cancelled`
   - `response_json TEXT NOT NULL DEFAULT '{}'`, `created_at REAL NOT NULL`, `resolved_at REAL`, `expires_at REAL`
   - *Regeln:* Einmalige Beantwortung (atomares `UPDATE ... WHERE status='pending'`), zeitlich begrenzt (Ablauf = Fail-Closed / Deny), strikt auf tatsächlich angefragte Rechte beschränkt; doppelte/verspätete/fremde Antworten werden abgewiesen.

6. **`schedules`** (P1 · Persistente Timer/Crons)
   - `schedule_id TEXT PRIMARY KEY`, `room_id TEXT NOT NULL`, `seat_handle TEXT NOT NULL`, `kind TEXT NOT NULL` (`once` | `cron`), `expr TEXT NOT NULL`, `prompt TEXT NOT NULL`, `budget_json TEXT NOT NULL DEFAULT '{}'`, `missed_policy TEXT NOT NULL DEFAULT 'coalesce_one'` (`coalesce_one` | `skip_missed`), `status TEXT NOT NULL`, `next_run_at REAL`, `last_run_id TEXT NOT NULL DEFAULT ''`, `created_at REAL NOT NULL`
   - *Regel:* Pro Aufgabe und Zeitpunkt existiert exakt ein Ausführungsbesitzer; Autorität und Budget werden zum Ausführungszeitpunkt erneut geprüft (`C2`, `S4`).

7. **Additive Spalten an bestehenden Tabellen:**
   - `rooms`: `parent_room_id TEXT DEFAULT ''`, `parent_event_seq INTEGER DEFAULT 0`, `worktree_enabled INTEGER NOT NULL DEFAULT 0`
   - `seat_sessions`: `parent_thread_id TEXT DEFAULT ''`, `worktree_path TEXT DEFAULT ''`, `last_usage_json TEXT DEFAULT '{}'`
   - `runs`: `attempt_id TEXT DEFAULT ''`, `goal_id TEXT DEFAULT ''`
   - `concile_app_state` liefert additiv `goals`, `pending_interactions` und `effective_seat_policies` im bestehenden `state_version`-Long-Poll, ohne ältere Clients zu brechen (`S1`).

---

## 4. Verbindliche Funktionspakete & Abnahmekriterien

### 4.1 P0-A · Status, Steuerbefehle und Berechtigungen (eigenständig auslieferbar)

| ID | Vertrag | Messbare Abnahme |
| --- | --- | --- |
| **P0-A1** | **Typisiertes `/goal`-Parsing & Single-Owner-Guard:** `/goal` und `/goal status` lesen ohne Modell-Turn. `pause`, `resume`, `clear` und `budget` werden exakt erkannt. `/goal -- <text>` setzt Zieltexte mit reserviertem Anfangswort. `clear` löscht aktive Zielbindung nach bestätigtem Stop+Clear und behält den Auditverlauf; bleibt bei ungeklärter Ausführung als `clear_requested` sichtbar. Kein implizites Ersetzen eines aktiven Ziels. In P0/P1 erfordert `/goal <objective>` exakt einen Ziel-Seat (`S2`). Nicht unterstützte Kontrollbefehle quittieren ohne Provider-Mutation. | Unit- & Dispatch-Tests für Leerargumente, Zusatztext, Escape, Multi-Seat-Ablehnung, Seat-Adressierung und ungeeigneten Provider. `/goal reset the flaky test` darf niemals `clear` auslösen. |
| **P0-A2** | **Wahrheitsgetreue Turn-/Run-Status & Partial-Erhalt:** Kein Adapter maskiert Prozessfehler, `result_error` oder `turn.status in ("failed", "interrupted")` durch vorhandenen Teiltext. Gruppen-Run-Status unterscheidet `completed`, `partial_error`, `cancelled`, `error`. Teiltext ohne finalen Chat-Event wird vor `finish_run` und im Reaper als `system_note`-Partial-Checkpoint (`D5`) dedupliziert gesichert, sodass `compact=True`-Polls denselben wiederaufnehmbaren Fortschritt zeigen. | 4 Adapter-Tests (Teiltext + Fehler/Abbruch), gemischter Gruppen-Run, Stop und verwaister Run. Poll mit `compact=True` und `compact=False` zeigen identischen Fortschritt. |
| **P0-A3** | **Durchsetzbare Berechtigungen (Zero-Bypass):** AGY `workspace-edit` entfernt `--dangerously-skip-permissions` und respektiert Workspace-Grenze/Freigabepolicy. Hermes `--safe-mode` gilt ausschließlich als Troubleshooting, niemals als `read-only`. `read-only` sperrt sämtliche direkten und indirekten Schreib-/Ausführungswege (Dateien, Shell, Code-Exec, mutierende MCP-Tools). Kann ein Adapter einen Modus (z. B. `workspace-edit` ohne P1-Bridge oder Hermes `read-only` bei gebündeltem `file`-Toolset) nicht nachweisbar durchsetzen, meldet `effective_access_mode` den Modus ehrlich als `unavailable`/blockiert (`R3`, `S3`). | Adapter-CLI-Tests + isolierter Schreibversuch in Temp-Workspace (inkl. Shell & MCP-Tool). Konfigurierte und effektive Policy stimmen nachweisbar mit UI-Anzeige überein. |
| **P0-A4** | **Codex `/compact`, Seat-Steering & gezieltes `/stop`:** Codex `/compact` wartet auf `item/completed(type="contextCompaction")` **und** `turn/completed` vor optionalem Fokus-Turn. `turn/steer` adressiert `(room_id, seat_handle, run_id)` und übergibt zwingend `expectedTurnId`; mehrdeutiger, veralteter oder fehlender Zielbezug wird vor dem RPC abgelehnt. `/stop [@seat]` stoppt gezielt einen Seat oder ohne Target den Raum. | Tests mit verspäteten, fremden, doppelten und fehlgeschlagenen Compaction-Events; zwei Codex-Seats im selben Raum unabhängig steuerbar; Stop hält laufende und eingereihte Ausführung zuverlässig an. |

### 4.2 P0-B · Wiederaufnehmbares Codex-Ziel (Option-C-Referenzpfad)

| ID | Vertrag | Messbare Abnahme |
| --- | --- | --- |
| **P0-B1** | **Frühe Session-Bindung & getrennter Kontext-Cursor:** Jeder Adapter ruft `on_session_bound(external_thread_id, transport)` beim ersten autoritativen Signal auf — bei Codex **vor** `thread/goal/set` und `turn/start`. `seat_sessions.last_projected_seq` rückt unabhängig erst nach bestätigter Kontextzustellung vor. | Abbruch vor dem ersten Delta und nach erstem Teilresultat: Session-ID bleibt in DB; Absturz zwischen Session-Bindung und Zustellung überspringt keine Chat-Nachrichten. |
| **P0-B2** | **Zweistufiges Fencing-Lease & atomare Request-Dedup:** Umsetzung von `seat_leases` (`R1`) und Vorab-Reservierung in `request_dedup` (`R2`) über alle Eintrittspfade inkl. `--standalone`. Worker-Transport per UDS + authentifiziertem Loopback-HTTP + Versions-/Pfad-Handshake + `worker/drain` (`D1`, `D6`). | 2 echte Prozesse auf derselben temporären DB: gleichzeitige Requests, raumübergreifend referenzierte Provider-Session, noch aktiver Altvorgang nach Lease-Ablauf, doppelte Request-ID (gleiche vs. abweichende Payload), unauthentifizierte HTML-/Tool-Aufrufe, Einmal-Capability, fremder Loopback-Origin, abgelaufene Web-Session und Drain mit aktivem Run. Ein HTTP-Client ohne private UDS-Autorisierung kann allein durch Abruf öffentlich erreichbarer Routen keine Tool-Session erlangen. |
| **P0-B3** | **Multi-Turn-Goal-Observer & vollständiger Codex-Lifecycle:** Der Codex-Observer bleibt über mehrere Goal-Turns an `thread_id` gebunden; `turn/completed` schließt nur den Turn ab, nicht das Goal. Verarbeitet `turn/started`, `turn/completed`, `thread/goal/updated`, `thread/goal/cleared`, `thread/status/changed`, `thread/tokenUsage/updated`, `turn/diff/updated`, `turn/plan/updated`, `account/rateLimits/updated`. `status` liest via `thread/goal/get` ohne Modell-Turn; `pause`/`resume` schalten auf derselben `goal_id`; Budget- und Provider-Limit-Grenzen werden respektiert. | Mehrstufiges Codex-Goal über ≥2 Turns; Status, Pause, mehrfaches Resume, Budgetgrenze, Clear und unterbrochener Kontrollrequest erzeugen exakt die definierten Übergänge. |
| **P0-B4** | **Re-Attach & 4-Stufen-Reconcile ohne blinden Replay:** MCP-Client-Reconnect beobachtet den laufenden Worker-Turn ohne Abbruch. Provider-Daemon-Reattach (`codex app-server daemon/proxy`) wird separat verifiziert; fehlendes Reattach zählt als ausgefallene Beobachtung (`R5`). Nach Worker-Ausfall: (1) Live-Probe (`thread/read`, `thread/goal/get`, `thread/turns/list`), (2) aktiver Turn → Re-Attach, (3) nachweislich sauberer Abschluss ohne offene Seiteneffekte → fortsetzbar unter derselben `goal_id`, (4) ungeklärter Schreibausgang (auch bei `idle` oder `completed` ohne Seiteneffekt-Beleg!) → `needs_reconcile` (`outcome_unknown`), Blockade von Replay, `codex exec`-Fallback und Provider-Wechsel (`R4`). | **5 Pflicht-Ausfallszenarien:** (A) MCP-Host-Restart bei laufendem Worker, (B) Worker-Kill vor erstem Delta, (C) Worker-Kill nach Dateimutierung vor Ergebnis-Empfang (0 doppelte Mutationen!), (D) Transportverlust nach Annahme von `turn/start` vor ACK / zwischen Turn 1 & 2, (E) zweiter Host auf derselben Session. |
| **P0-B5** | **Workspace-Truth-Anchor & getrennte Recovery-Aktionen:** Kanonisches Git-Root über Git-Interface erkennen (inkl. Worktrees & Subdirs); Vorher/Nachher-Referenz inkl. Diff und relevanten unversionierten Dateien. In Nicht-Git-Workspaces begrenztes Inhaltsmanifest (stabiler Content-Hash, `mtime`/Größe nur als Erfassungsfilter) über beobachtete Dateien; unbekannte Pfade und externe Seiteneffekte bleiben explizit `needs_reconcile`. P0-B zeigt den ungeklärten Versuch und bietet die explizite Auswahl `resume_from_checkpoint` oder `discard_goal` anhand eines versionierten `reconcile_confirm`-Eintrags an. Die Antwort bindet Zielrevision, Attempt und beobachtete Workspace-Referenz; veraltete Antworten benötigen eine neue Vorschau. **Dateien wiederherstellen** (`restore_files`, nur mit Vorschau und geprüfter Basis) folgt mit Rewind in P1 als separate Aktion (`R4`). Keine Geheimnisse oder pauschalen Workspace-Kopien in der DB. | Crash-Tests in Git-Repo, Nicht-Git-Ordner, mit unversionierter Datei, Änderung außerhalb des Manifests und simuliertem externen Seiteneffekt. Verifikation, dass `discard_goal` keine Dateien verändert. |

### 4.3 P1 · Harness- und Slash-Parität (Approvals → Registry → ACP)

| ID | Vertrag | Messbare Abnahme |
| --- | --- | --- |
| **P1-C1** | **Bidirektionale Approvals, Rückfragen, Telemetrie & Anhänge:** Strukturierte `pending_interactions` für Codex `ServerRequest` (Approvals, `requestUserInput`, Elicitation), Claude Permission-Prompts und ACP `session/request_permission`. Einmalige, zeitlich begrenzte, rechtegebundene Antworten; Reconnect zeigt offene Anfragen; Rechteänderung nach Resume erzwingt Neuprüfung. Strukturierte Projektion von Tool-Fortschritt, Plänen, Diffs, Token-/Kontext-Usage, Kosten und Rate-Limits. Datei-/Bild-Anhänge in `~/.concile/attachments/<room_id>/` (`0700`/`0600`), Symlink-Verbot, MIME-/Größen-Limit, Kaskaden-Cleanup bei `delete_room`, Redaktion (`C3`, `S3`). | Tests für doppelte/verspätete/fremde Antworten, Ablauf (Fail-Closed), Reconnect während offener Freigabe, Rechteänderung nach Resume, erlaubte vs. abgelehnte Anhänge & Symlink-Abweisung. |
| **P1-C2** | **Dynamische Capability- & Slash-Registry:** Deklarativer Katalog pro Seat/Version/Transport mit 4 Ausführungsarten (`native`, `concile`, `prompt_template`, `native_ui_only`), Herkunft, Mindestversion, Rechten und Multi-Seat-Vorabvalidierung vor Mutation. Kontrollbefehle fallen nie auf Prompt-Vorlagen zurück. Dynamische Updates aus Workspace-Skills (`.agents/skills`, `.claude/skills`, `.codex/skills`, `~/.hermes/skills`), Codex `skills/list`, `agy agents` und ACP `available_commands_update`. Trilingual (`en`/`de`/`zh-TW`). | Palette-Tests in allen 3 Sprachen, Namenskollisionen, gemischte Seat-Capabilities, fehlende Kontrollfunktion ohne Prompt-Fallback. |
| **P1-C3** | **Vollständiger SOTA-Slash-Umfang & Rewind-Transparenz:** Goal-Lifecycle & Budget, Session (`/fork` mit nativem Thread-Fork + Herkunft, `/rewind` mit expliziter Vorschau *Nur Verlauf* vs. *Verlauf + Dateien*, `/clear`, `/compact`, `/btw`), Steuerung/Automation (`/steer`, `/schedule` mit `coalesce_one`/`skip_missed` + Budget-/Rechteprüfung zur Laufzeit, `/browser`, `/review [uncommitted|branch|commit|ultrareview]`, `/stop`), Inspektion (`/diff`, `/context`, `/usage`, `/tasks`, `/add-dir`, `/worktree`, `/model`, `/effort`, `/mode`) und Discovery (`/skills`, `/agents`, `/mcp`, `/hooks`). `/plan` schaltet unterstützte Seats tatsächlich um; `/grill-me` nutzt `requestUserInput`. | Contract-Test oder Native-UI-Verweis je Tabellenbefehl; Rewind-Bestätigungstest (Chat vs. Dateien); Schedule-Sleep-Coalescing-Test (6 verpasste Intervalle → max. 1 Lauf). |
| **P1-C4** | **Claude, AGY, Hermes & Universal ACP + Pi:** (1) **Claude:** natives `-p "/goal"` + `--resume` (getrennte User-Kontextzustellung ohne seiteneffektfähigen Pre-Sync-Turn, `R5`; Concile-Gesamtbudget über Restarts). (2) **AGY:** warme Folgeturns via `--input-format stream-json` strikt nach `result`; CLI-interne `/model`/`/usage` als Einzel-`--print` (`S3`); natives `/goal` über Print/ACP separat verifiziert. (3) **Hermes:** lokale Stream-JSON-/Goal-Fähigkeit per Contract-Test prüfen vor nativer Freischaltung. (4) **Universal ACP-Adapter (`concile/acp_adapter.py`):** JSON-RPC 2.0, Capability-Handshake für optionale Load/Resume-Fähigkeiten, `agy acp` + `opencode acp` als erste 2 Konformitätsfälle, danach `hermes acp` und Registry-Provider. (5) **Pi-Adapter (`concile/pi_adapter.py`):** `pi --mode rpc` (inkl. echtem Read-Only via `--tools read,grep,find,ls`). | Je Harness Start-, Abbruch-, Status-, Resume- und Budget-Contract-Test; ACP-Konformitätssuite gegen `agy acp` und `opencode acp`; getrennte Capability-Flags für warme Folgeturns vs. echtes Mid-Turn-Steering. |

### 4.4 P2 · Worktree-Isolation, Gruppen-Workflows & Alien Science

| ID | Vertrag | Messbare Abnahme |
| --- | --- | --- |
| **P2-E1** | **Git-Worktree-Isolation pro schreibendem Seat:** Isolierte Worktrees auf gleicher Ausgangsreferenz unter `~/.concile/worktrees/<room_id>/<seat_handle>/` (nur bei erkanntem Git-Repo; Nicht-Git-Fallback = Read-Only-Proposals + 1 expliziter Writer). Split-Ansicht zeigt Diff-Stat, Test-Status und explizit bestätigte Patch-Übernahme. Cache-Sharing und `/worktree prune` verletzen weder Isolation noch ungeprüfte Nutzeränderungen. | Zwei Writer editieren dieselbe Datei ohne Kreuzmutation; Review prüft gegen unveränderte Diff-Basis; Verwerfen löscht keine Nutzeränderungen. |
| **P2-E2** | **Strukturierte Gruppen-Workflows, Verifier & Provider-Übergabe:** `/teamwork`, `/swarm`, `/research`, `/review`, `/brainstorm`, `/learn` und `/alien-science` als wiederaufnehmbare Workflows mit strukturierten Ergebnissen (`--json-schema`/`outputSchema` wo unterstützt), Belegen, Gegenbefunden und UI-Button für `record_decision` (ohne Bruch des append-only Pi-DOMs, `S4`). Ein unabhängiger Verifier-Seat (eigenes Budget-Cap) kann gegen überprüfbare Kriterien ein Goal abnehmen oder mit Gegenbelegen zurückweisen. Provider-Übergabe (`handover_confirm`) zeigt Ziel, offenen Schritt, Diff-Referenz, Testbelege, Restbudget und prüft Rechte vor Datenweitergabe. | Unterbrechung & Fortsetzung mitten im Workflow; Builder behauptet Abschluss ohne Beleg → Verifier weist zurück; ohne bestätigte Übergabe erhält neuer Provider keine Workspace-Daten. |
| **P2-E3** | **Qualitative Alien-Science-Synthese & falsifizierbare Evaluation:** Alle 6 kanonischen Atome (`A001` Journal, `A002` Worktree, `A003` Unabhängiger Verifier, `A004` Capability-Handshake/ACP, `A005` Workspace-Truth-Anchor, `A006` Detached Execution/Steering), Kontroll-Variante (`A001+A004+A006`) und 2 Brücken werden ohne erfundene Scores dokumentiert und experimentell geprüft: **H1 (Brücke 1 `A001+A003+A005`):** im Crash-Test nach Dateimutierung 0 doppelte Aktionen, korrekter Endstatus und ≤1 Nutzeraktion vs. Chat-Replay; **H2 (Brücke 2 `A002+A003+A006`):** bei gleichem Budget mehr reproduzierbare Gegenbeispiele pro Aufgabe vs. offener `/discuss`-Runde. Neuheit bleibt ungeprüfte Hypothese bis zur Messung. | Reproduzierbare Benchmark-Skripte/Fixtures für H1 und H2 mit dokumentierter Baseline, Budget, Metriken und Grenzen. |

---

## 5. Anforderungs-Traceability (Beide Erstentwürfe + Beide Reviews)

| Quelle | Ursprüngliche ID / Abschnitt | Abgedeckt in `concile-sota-spec-v1.md` |
| --- | --- | --- |
| Sol Spec | `D1`–`D4` | §2 (`D1`–`D4`, `D6`), §3.1 |
| Sol Spec | `A1`–`A4` | §4.1 (`P0-A1`–`P0-A4`) |
| Sol Spec | `B1`–`B5` | §3.1, §4.2 (`P0-B1`–`P0-B5`) |
| Sol Spec | `C1`–`C4` | §4.3 (`P1-C1`–`P1-C4`) |
| Sol Spec | `E1`–`E3` | §4.4 (`P2-E1`–`P2-E3`) |
| Sol Spec | Migration, Nachweise & Grenzen | §1.2, §3.1, §6 |
| Neon Spec | §1–§2 (Option C, Ledger, Reconcile) | §1, §2, §3, §4.2 |
| Neon Spec | §3–§4 (Basic, Permissions, Slash-Matrix) | §4.1, §4.3 |
| Neon Spec | §5–§6 (ACP, Pi, Worktrees, Alien Science) | §4.3 (`P1-C4`), §4.4 (`P2-E1`–`P2-E3`) |
| Sol Review | `R1`–`R5` + 4 Entscheidungen + Präzisierungen | §2 (`D1`–`D5`), §3.1 (`seat_leases`, `request_dedup`), §4.1–§4.3 |
| Neon Review | `S1`–`S4` | §2 (`D1`, `D2`, `D6`), §3.1, §4.1 (`P0-A1`, `P0-A3`), §4.3 (`P1-C1`, `P1-C3`, `P1-C4`), §4.4 (`P2-E2`) |

---

## 6. Migration, Testpyramide & Workflow-Governance

1. **Migration & Downgrade:** Additive Schema-Migration wird gegen eine temporäre DB auf v0.4.1-Schema getestet. Downgrade erfolgt ausschließlich nach `worker/drain`, DB-Backup und dokumentierter Wiederinbetriebnahme; unsichere Providerzustände bleiben sichtbar.
2. **Testpyramide (Mindestnachweise):**
   - Bestehende 39 Tests + neue deterministische Unit-/Regressionstests (Offline/CI).
   - Echte Mehrprozess- & Ausfalltests (Szenarien A–E in `P0-B4`, Git + Nicht-Git in temporären Verzeichnissen, da der Projektordner selbst kein `.git` enthält).
   - Authentifizierte Live-Provider-Neustarttests pro als nativ ausgeliefertem Harness mit dokumentierter Mindestversion (falls Credentials in einer Umgebung fehlen, explizit getrennt kennzeichnen).
3. **Nachgelagerter Umsetzungs- & Review-Workflow (gemäß Nutzerauftrag):**
   1. Gegenseitige Freigabe dieser Spec (`v2`, ohne offene blockierende Befunde, innerhalb max. 8 Diskussionsbeiträgen).
   2. Ableitung und gegenseitiges Review des konkreten Implementierungsplans aus derselben freigegebenen Spec.
   3. Umsetzung des Plans durch **Neon (`@antigravity`)**; unabhängiges Review von Code und Nachweisen durch **Sol (`@codex`)**.
   4. Finales Review und Refactoring durch einen von Neon gestarteten Subagenten auf dem lokal bestätigten Modell **`claude-opus-5-5-high`** — der Lauf muss tatsächliche Subagenten-ID, Modell, Einstellung und geprüften Umfang ausweisen.
   5. Abschließendes Diff- und Test-Review der Arbeit von Opus durch **Neon (`@antigravity`)**.

## 7. Auflösung in Diskussionsbeitrag 3/8

Sol übernimmt Neons S1–S4. D6 trennt öffentlichen HTML-Shell und den Besitzer des privaten Worker-Kanals. Der wiederaufnehmbare P0-Pfad enthält bereits eine deduplizierte Recovery-Interaktion zu B4/B5. Die übrigen Freigaben und Datei-Restore behalten ihren P1-Scope. Diese Präzisierungen ändern weder das ausgewählte Tier-Modell noch die P0/P1/P2-Ziele.
