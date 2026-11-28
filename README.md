# Concile — Standalone Multi-Provider AI Group Chat (EN / 繁體中文 / DE)

Standalone multi-provider group-chat plugin for **Google Antigravity**, **ChatGPT / Codex Desktop**, **Claude Desktop**, and **Hermes Desktop** — with built-in i18n (**English**, **Traditional Chinese / Taiwan `zh-TW`**, and **German `de`**), pure Python 3.9+ stdlib runtime, and zero external Python runtime dependencies.

## Multilingual (i18n)
- **Live language switcher** in the header (`🌐 EN` / `🌐 繁中` / `🌐 DE`), synced across all hosts via `~/.concile/concile.db`.
- **URL override:** `http://127.0.0.1:8787/?lang=en`, `?lang=zh-TW` (or `?lang=tw`), `?lang=de`.
- **Hermes CLI / Desktop:** `/concile lang en`, `/concile lang zh-TW` (or `tw`), `/concile lang de`, or env `CONCILE_LANG=zh-TW`.
- Default fallback is `en`, with automatic browser / host / environment detection.

## Teilnehmer (Provider) im Chat
- **Antigravity** (`agy` CLI — Gemini 4 / Claude, `--effort`, explizites `turbo`, eingeschränkte Modi bis zum Nachweis einer vollständigen Werkzeuggrenze gesperrt, nativer Goal-Start über `--print`, reguläre Folgeturns per `--input-format stream-json` nach dem vorherigen `result`)
- **ChatGPT / Codex** (`codex app-server` — GPT-6.x, Reasoning Effort, explizites `full-access` mit interaktiven Anfragen; `read-only` und `workspace-edit` wegen externer MCP-Werkzeuge gesperrt; natives `/goal` + `/compact` + `/review` + `/fork` + Live-Steering)
- **Claude Code** (`claude` CLI — Opus / Sonnet / Fable / Haiku, `--effort`, verifiziertes `read-only` via `--restricted --strict-mcp-config`, bidirektionale `workspace-edit`-Approval-Bridge über `--restricted --strict-mcp-config --input-format stream-json --permission-prompts host` mit einer begrenzten Dateitool-Auswahl, `full-access`, natives `/goal` + `--max-budget-usd` + `--add-dir` + `--json-schema` + `--fork-session`)
- **OpenCode (`opencode acp`), Antigravity (`agy acp`) und Hermes (`hermes acp`)** (`concile/acp_adapter.py` — ACP v1 `initialize`, Capability-Gating, dynamische `available_commands_update`-Discovery, `session/request_permission` mit einmaliger Freigabe; eingeschränkte Modi sind mangels durchsetzbarer Begrenzung providerseitiger Tools gesperrt)
- **Pi Coding Agent (`pi --mode rpc`)** (`concile/pi_adapter.py` — echtes verifiziertes `read-only` via `--tools read,grep,find,ls --no-mcp --no-extensions`, `workspace-edit` mangels Pfadgrenze gesperrt, persistenter RPC-Stream und natives Live-Steering `steer`)
- **Hermes Agent** (`hermes` CLI — optional, Profile, `--reasoning`, `full-access`; `read-only`/`workspace-edit` ehrlich als `unavailable` blockiert, `--safe-mode` nie als Read-Only)

Ein frischer Standardraum aktiviert Antigravity, Codex und Hermes im konfigurierten Lesemodus. Diese drei Adapter blockieren dabei den Start. Für einen lesenden Turn lässt sich ein verfügbarer Claude- oder Pi-Seat mit nachgewiesenem Lesezugriff aktivieren. Weitergehende Rechte erfordern eine ausdrückliche Auswahl.

Normale Nachrichten ohne `@` gehen an alle aktivierten Teilnehmer. Eine Nachricht mit `@codex` fordert nur Codex zur Antwort auf. Frage und Antwort bleiben im gemeinsamen Verlauf und stehen den anderen Teilnehmern bei ihrem nächsten Turn als Kontext zur Verfügung. Die Schaltfläche „Diskutieren“ und `/discuss` starten eine eigene Runde über die bisherigen Beiträge. Teilen sich mehrere schreibfähige Teilnehmer denselben Ordner, führt Concile ihre Chat-Turns nacheinander aus.

Alle Hosts teilen sich eine gemeinsame SQLite-WAL-Datenbank (`~/.concile/concile.db`) und verbinden sich über einen langlebigen, benutzerprivaten Concile-Worker (`~/.concile/run/worker.sock`, Dir `0700`, Socket `0600`). Bestehende MCP-Host-Konfigurationen (`concile_server.py --data-dir ~/.concile`) proxien automatisch an diesen Worker.

## Installation (update-sicher)
```bash
chmod +x scripts/install.sh
./scripts/install.sh --all
```

Einzelne Hosts: `--antigravity`, `--codex`, `--claude`, `--hermes`.

## Worker, HTTP-Auth & Lokaler Web-/Hermes-Modus (P0 / P1 / P2)
```bash
# Kanonischer Worker + Loopback-HTTP-Bridge:
python3 concile_server.py --worker --http --host 127.0.0.1 --port 8787 --data-dir ~/.concile

# Status & geordneter Drain vor Upgrade/Rollback:
python3 concile_server.py --status --data-dir ~/.concile
python3 concile_server.py --drain --data-dir ~/.concile
```
Der Worker spricht das private Protokoll **v2**. Vor einem Wechsel den laufenden Worker über die zu ihm gehörende CLI mit `--drain` sperren. Mit `--status` prüfen, dass alle laufenden Arbeiten beendet sind. Die SQLite-Datenbank konsistent sichern. Anschließend Worker, Launcher und UI gemeinsam auf den neuen Stand bringen. Für ein Rollback denselben Ablauf mit der zum laufenden Worker passenden CLI verwenden. Den gesicherten Datenstand und die zugehörige Programmversion gemeinsam wiederherstellen, nachdem zwischenzeitlich entstandene Daten gesichert sind.

#### Codex-Daemon für laufende Goals

Ein eigener Codex-App-Server kann einen bereits angenommenen Goal-Turn ausführen, während der Concile-Worker neu startet. Dafür einen eigenen Unix-Socket in einem benutzereigenen Verzeichnis mit Modus `0700` verwenden. Der Daemon muss den Worker überleben. In einem separaten Terminal starten:

```bash
mkdir -p -m 700 "$HOME/.concile/codex-daemon"
codex app-server --listen "unix://$HOME/.concile/codex-daemon/agent.sock"
```

Beim Start des zugehörigen Workers denselben absoluten Socketpfad angeben:

```bash
CONCILE_CODEX_DAEMON_SOCKET="$HOME/.concile/codex-daemon/agent.sock" \
  python3 concile_server.py --worker --data-dir "$HOME/.concile"
```

Die Wiederanbindung prüft Daemon, Thread, Goal und die native Abstammung des laufenden Turns gegen den gespeicherten Versuch. Ein laufender Kindturn braucht eine nachweisbare Verbindung zum ursprünglichen Turn. Neue Rückfragen gehen nach der Wiederanbindung an den aktuellen Worker. Bei einem ersetzten Socket oder unklarem Ausgang führt der Worker den regulären Recovery-Abgleich aus. Ohne die Umgebungsvariable verwendet Concile weiterhin stdio. Zum Zurückwechseln den Worker drainen, das Ende laufender Goals prüfen und den Worker ohne diese Variable starten. Der opt-in [Live-Test](scripts/live_codex_reattach.py) verwendet eigene temporäre Prozesse und eine eigene Datenbank.

Der Browser erhält die öffentliche HTML-Shell über `GET /`. Hermes öffnet den Browser lokal über eine kurzlebige, einmalige UDS-Capability im URL-Fragment. Die UI entfernt das Fragment sofort und tauscht es per `POST /api/session/exchange` gegen ein portbenanntes `HttpOnly`-Cookie mit `SameSite=Strict` und einen sitzungsgebundenen Nachweis. Den Nachweis hält der Tab für Reloads in `sessionStorage`. `POST /api/tool` verlangt eine passende Sitzung, `X-Concile-Proof` sowie den exakten Loopback-Host und Origin. Beim Worker-Neustart verfallen Sitzungen und Nachweise.

- **Bidirektionale Approvals & Rückfragen (`P1-C1`, `D3`):** `pending_interactions` (`approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, `handover_confirm`) mit striktem Room-/Seat-/Policy-Hash-Scoping, Timeout-Fail-Closed und Rollback-Toggle (`set_interactive_approvals_enabled(False)`).
- **Dynamische Capability- & Slash-Palette (`P1-C2`, `P1-C3`):** Einheitliche Deklarativ-Registry mit 4 Ausführungsarten (`native`, `concile`, `prompt_template`, `native_ui_only`), Workspace-Skill-Discovery (`.agents/skills`, `.claude/skills`, `.codex/skills`, `~/.hermes/skills`) mit kollisionssicherer Disambiguierung ohne Überschattung eingebauter Steuerbefehle. `native_ui_only` (`/login`, `/logout`, `/keybindings`, `/config`) wird nie headless ausgeführt; Steuerbefehle fallen nie still auf Prompt-Templates zurück.
- **Vollständige Slash-Familien (`P1-C3`, `P1-C4`):**
  - Codex unterstützt den nativen Goal-Lifecycle mit Status, Pause, Resume, Budget und Clear. Claude erhält bei Goal-Start und Resume ausschließlich den autorisierten Zieltext. Der übrige Gesprächskontext wartet auf den nächsten regulären Turn. Bei AGY sind Goal-Start und Status verfügbar. Für Pause, Clear, Änderungen am laufenden Budget und ein natives Resume fehlt ein bestätigter Providervertrag. Endet ein Goal-Turn ohne belegten Zielstatus, fordert Concile einen Abgleich an.
  - Ein adressierter `/fork` verzweigt die Sessions der ausgewählten Seats. Codex liefert die neue Thread-ID beim Fork. Claude bindet die neue Session beim ersten regulären Kind-Turn mit `--resume --fork-session`. Für weitere Provider kopiert Concile den Raumverlauf. Der Kindraum protokolliert das Ergebnis je ausgewähltem Seat.
  - `/plan on` setzt einen separaten Lesemodus bei Seats mit durchsetzbarem Lesezugriff. `/plan off` gibt die konfigurierten Rechte wieder frei. `/grill-me` nutzt bei Codex den Planmodus des App-Servers und benötigt aktivierte interaktive Eingaben. Ein Interview gilt als erfolgreich, wenn Codex mindestens eine strukturierte Rückfrage gestellt und auf alle Fragen Antworten erhalten hat. Für Folgeturns stellt Concile den vorherigen Modus direkt nach der Startbestätigung wieder her.
  - Session & Rewind: `/fork [Titel]`, `/rewind [seq] [chat|files]` (mit Bestätigungskarte & Git-Baseline-Prüfung), `/clear [@seat]`, `/compact [Fokus]`, `/btw <Frage>`
  - Steuerung & Automation: `/steer <Hinweis>` (Codex / Pi / OpenCode nativ), `/schedule list|once|cron|pause|resume|delete`, `/review [uncommitted|branch|commit|ultrareview]`, `/discuss`, `/stop [@seat]`
  - Inspektion & Konfiguration: `/plan [on|off|Aufgabe]`, `/grill-me`, `/boost`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir <Pfad>`, `/worktree status|create|diff|apply|prune|enable|disable`, `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks`
  - Strukturierte Workflows (`P2-E2`): `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science`
- **Scheduler**. Jeder fällige Termin erhält vor dem Dispatch eine gespeicherte Ausführungs-ID. Status, Restbudget und Providerkonflikte werden beim Start geprüft. Eine nicht durchsetzbare Grenze sperrt den Lauf. Ein einmaliger Termin erreicht seinen Endstatus mit dem beobachteten Ergebnis.
- **Anhänge**. Die Auswahl im Composer gilt für die nächste reguläre Nachricht. Aktivierte, berechtigte Codex-Seats erhalten Bilder und unterstützte UTF-8-Textformate über `app-server`. PDF kann im Raum abgelegt werden. Eine Nachricht mit PDF oder einem nicht unterstützten Empfänger wird vor dem Provideraufruf abgewiesen. Pro Datei gelten 10 MiB. Der Server prüft die gespeicherten Bytes und die Freigabe je Empfänger.
- **Per-Seat Git-Worktree-Isolation & Verifier-Workflows (`P2-E1`, `P2-E2`):** Isolierte detached Git-Worktrees pro schreibendem Seat auf identischem `base_commit`, Nicht-Git-Single-Writer-Fallback, hash-verifiziertes `preview_patch` → `apply_patch` mit Drift-Schutz, sicheres Prunen nur nachweislich sauberer Concile-Worktrees sowie wiederaufnehmbare Workflows mit unabhängigem Verifier-Gate (D4-Kriterien-Immutabilität) und bestätigtem Provider-Handover (`handover_confirm`).

## Architektur & Performance
- **SQLite:** gepoolte Verbindungen, `BEGIN IMMEDIATE`-Schreibtransaktionen (atomar über alle Host-Prozesse), additive Migrationen (`goals`, `goal_attempts`, `seat_leases`, `request_dedup`, `pending_interactions`, `schedules`, `workflows`), partieller Index für laufende Runs.
- **Streaming & Partial-Checkpoints:** Token-Deltas werden im Speicher zusammengeführt; unterbrochener Teilfortschritt und terminale Fehler werden atomar als `system_note`-Checkpoints dedupliziert gesichert. Strukturierte Telemetrie (`usage`, `cost_usd`, `plan`, `diff`, `rate_limits`) wird in Events, Runs und Seat-Sessions persistiert.
- **State-Polls:** `concile_app_state` liefert `state_version`/`rooms_hash` plus additiv `goals`, `pending_interactions`, `effective_seat_policies`, `workflows`, `worktrees`, `attachments` und `schedules`.

## Tests & Build
```bash
uv run --with pytest pytest -q -p no:cacheprovider
npm --prefix ui run build
python3 -m compileall -q concile concile_server.py
```
