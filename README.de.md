<div align="center">

<img src="concile/logo.svg" width="76" height="76" alt="" />

# Concile

**Eigenständiger Multi-Provider-KI-Gruppenchat & Konsens-Arbeitsbereich**  
für **Google Antigravity**, **ChatGPT / Codex Desktop**, **Claude Desktop** und **Hermes Desktop / CLI**

[![Version](https://img.shields.io/badge/Version-1.7.0-1A73E8)](#)
[![Lizenz: MIT](https://img.shields.io/badge/Lizenz-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B%20nur%20Stdlib-3776AB)](#)
[![Protokoll](https://img.shields.io/badge/MCP%20Apps-SEP--1865-00A86B)](#)
[![UI-Bundle](https://img.shields.io/badge/UI--Bundle-518.9%20KiB%20CSP--sicher-orange)](docs/ARCHITECTURE.md#8-frontend-uisrc)
[![CI](https://github.com/SiaoZeng/concile/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/SiaoZeng/concile/actions/workflows/ci.yml)

<p>
  <a href="README.md">English</a> ·
  <strong>🌐 Deutsch</strong> ·
  <a href="README.zh-TW.md">繁體中文（台灣）</a>
</p>

</div>

---

## Überblick

Mit **Concile** arbeitest du mit **Antigravity**, **ChatGPT / Codex**, **Claude Code**, **Pi Coding Agent**, **OpenCode (ACP)**, **Antigravity-/Hermes-ACP**, **Hermes Agent**, eigenen **ACP-Agents** und **OpenAI-kompatiblen HTTP-Endpunkten** (lokal oder entfernt) gleichzeitig in einem gemeinsamen, synchronisierten Gruppenchat direkt auf deinem lokalen Projektverzeichnis.

![Beispiel für einen Gruppenchat in Matt mit geöffneter Aktivitätsleiste](docs/images/room-matte.png)

**[Concile auf dem Desktop öffnen](docs/desktop-entrypoints.md)** geht je nach App über die Seitenleiste oder einen Tab im Chat. In Claude Desktop kannst du Claude bitten, Concile neben dem Chat zu öffnen. Prüfe vor dem Senden den Projektordner in der Kopfzeile. Ein Direktaufruf ohne Projekt öffnet den zuletzt aktualisierten aktiven Raum über alle Projekte hinweg.

Ein Klick auf einen lokalen `file://`-Link zeigt den vollständigen Pfad und die Aktionen **Kopieren** und **Öffnen**. Zum Markieren ziehst du die Maus über den Text. Auf dem Mac, auf dem Concile läuft, öffnet **Öffnen** gespeicherte Links im Projektordner mit Safari (HTML), QuickTime Player (Video), TextEdit (Text oder Markdown) oder Vorschau (PDF oder Bilder). Öffne nur vertrauenswürdige HTML-Dateien.

### Welcher Modus passt?

| Modus | Was geschieht nach dem Senden? |
|---|---|
| **Auto: Bis fertig** (Standard) | Ein Agent kann ohne `@` an seiner Aufgabe weiterarbeiten oder eine Antwort von einem anderen Agenten anfordern. Der Lauf endet, sobald alle fertig sind und keine Übergabe aussteht. Rückfragen an dich oder fehlender Fortschritt können ihn anhalten. |
| **Gruppenchat** | Die aktiven Agenten antworten parallel oder nacheinander. Mit einem exakten `@Namen` am Anfang wählst du den Empfänger. Beginnt eine Antwort mit der Adresse eines anderen Agenten, kommt dieser zu Wort. Ist die Warteschlange leer, endet der Austausch auch bei ∞. |
| **Manuell** | Die ausgewählten Agenten antworten eine Runde lang. |

Wähle in den Agenteneinstellungen **Parallel** für unabhängige Aufgaben. Alle gewählten Agenten starten mit derselben Frage. Im Gruppenchat erfolgt die direkte Übergabe an einen anderen Agenten nach der Runde und kann einen weiteren Aufruf kosten. Wähle **Seriell**, wenn die Agenten frühere Antworten brauchen oder dieselben Dateien bearbeiten. Im gemeinsamen Ordner sind parallele Änderungen nicht voneinander isoliert.

**Live-Übergaben.** Im Modus **Bis fertig** mit mindestens zwei parallel gestarteten Agenten kann ein Agent während seiner Antwort eine eigene Zeile wie `[CONCILE_STATUS status=handoff to=@astra reason="Migration prüfen"]` senden. Verwende den exakten Namen des aktiven Agenten. Ist er frei, kann er sofort starten. Ist er beschäftigt, erhält er wartende Anfragen gebündelt im nächsten Durchgang. Der Chat bestätigt die Zustellung, sobald der Provider den Kontext angenommen hat. Eine Antwort kann noch ausstehen. Zusätzliche Aufrufe können Kosten verursachen und zählen zum Rundenlimit. Doppelte Marker und sofortige Rückläufer werden unterdrückt; Stopp beendet offene Live-Übergaben sauber.

Im Gruppenchat warten neue Nachrichten in der Reihenfolge ihres Eingangs. Die aktuelle Runde endet zuerst. Danach hat deine nächste Nachricht Vorrang vor weiteren automatischen Übergaben. Bei einer direkten Ansprache zeigt das Eingabefeld an, ob der Text als Hinweis an einen wartenden oder aktiven Agenten geht.

**Nächster Lauf** setzt eine Obergrenze. Zur Wahl stehen ∞ (Standard für neue Räume), 3, 6, 12, 30, 60 oder 120 Runden. Der Gruppenchat bietet zusätzlich 1. Der Raum speichert Modus und Grenze für alle Fenster. Jeder Modellaufruf kann Kosten verursachen. Mit Stopp beendest du eine Folge von Antworten.

Bestehende Räume behalten ihre Einstellungen. Prüfe vor dem Senden den Modus und die Zugriffsrechte. Auch automatische Folgerunden nutzen die Rechte der jeweiligen Agenten. Siehe [Gesprächsablauf](docs/GROUP-CHAT.md) und [Langzeitaufträge](docs/LANGZEITAUFTRAEGE.md).

Bei einer Pause öffnet **Antworten** die Eingabe mit deinem Entwurf. Prüfe die Empfänger. Erst **Senden** startet den nächsten Lauf. Ein Agent kann eine Rückfrage übergeben, auch wenn sein eigener Teil erledigt ist.

### Funktionen

- Neben der Sprachauswahl stehen **System**, **Hell** und **Dunkel**. System folgt der Darstellung des Hosts, sonst dem Betriebssystem. Der Browser speichert die Wahl lokal, sofern er das zulässt.
- Unter **Provider → Raumeinstellungen → Raumdesign** wählst du **Matt** (Standard) oder **Metall**. Alle Clients mit derselben Concile-Datenbank teilen sich die Auswahl pro Raum. Hell und Dunkel bleiben unabhängig davon.
- **Chat** und **Split** teilen sich den Entwurf. Unter **Aktivität** siehst du wartende Sitze, gemeldete Kontextwerte und bestätigte Zugriffsrechte. **Provider** öffnet die Sitzliste, die Instanzen und die Raumeinstellungen. Klappe einen Sitz auf, um ihn zu bearbeiten. Prüfe Modell und Zugriff, bevor du einen neu hinzugefügten Sitz aktivierst.
- Mit **@** wählst du Empfänger. Die Schaltfläche zeigt, ob du sendest, einreihst oder einen Hinweis gibst. Modus und Rundenlimit wählst du über dem Verlauf. Direkt an einer Antwort kannst du einen einzelnen Sitz steuern oder stoppen.
- **Single-Layer Anti-Recursion & Lean MCP-Diät:** `concile` MCP läuft ausschließlich auf der Host-Ebene (`CONCILE_CHILD_SEAT=1` verhindert rekursive Child-Server), und Räume starten im schnellen `Lean MCPs`-Profil (pro Raum auf `Full MCPs` umschaltbar) inkl. 1-Klick-Effort-Wahl & `/compact`-Kontextanzeige.
- **Host-übergreifend synchronisiert:** Alle Desktop-Clients teilen sich eine lokale SQLite-WAL-Datenbank (`~/.concile/concile.db`, wird beim ersten Start sauber neu angelegt) über einen langlebigen, benutzerprivaten Worker (`~/.concile/run/worker.sock`, Rechte `0700`/`0600`).
- **Keine externen Python-Laufzeitabhängigkeiten:** Läuft vollständig auf der **Python 3.9+ Standardbibliothek** und liefert ein vorgebautes, netzwerkfreies Single-File-UI-Bundle (`ui/dist/concile.html`, strikte CSP `default-src 'none'`).
- **Kontextverwaltung** umfasst die automatische Komprimierung langer Sitzungen. Codex verwendet standardmäßig die [hybride Komprimierung](docs/compaction-strategies.md). Concile prüft den Thread vor der Zustellung und verfolgt laufende native Goals.
- Frühere Einträge findest du im jeweiligen Raum im schreibgeschützten **Aufgabenarchiv** der Anbieter-Einstellungen. Sie blockieren keinen Lauf. Das Ende eines externen Prozesses allein startet keine neue Runde.
- **Modellkontext** — Pro Instanz und Modell lassen sich das angefragte Codex-Fenster, ein lokales Budget für Antigravity ACP und die [Komprimierungsschwellen](docs/compaction-strategies.md) einstellen. Wenn Modell und Fenster vorgegeben sind, prüft Concile vor dem Senden die Modell-ID beim aktiven Codex-Server. Die Kontextanzeige zeigt die zuletzt gemeldete Fenstergröße.
- Bei interaktiven ACP-Autopilot-Runden erscheint nach fünf Minuten ohne Fortschritt ein Hinweis. Nach 15 Minuten pausiert der Autopilot. Laufende Werkzeuge und offene Freigaben sind ausgenommen. Mit `CONCILE_IDLE_TIMEOUT=0` ist längere Stille erlaubt.
- Bei einer ausdrücklichen Bitte um Diskussion oder Übergabe an einen beschäftigten Seat aus einer anderen Runde versucht der Autopilot nach Möglichkeit Live-Steering. Nach 15 Minuten meldet er die Verzögerung oder erlaubt dem fragenden Seat einen unabhängigen Schritt innerhalb des Rundenlimits. Der laufende Turn bleibt aktiv. Mit `CONCILE_AUTOPILOT_DISCUSS_WAIT_S=0` lässt sich diese Frist abschalten.
- **Live-Mehrsprachigkeit (`EN` / `DE` / `zh-TW`):** Sofort umschaltbar im Header (`EN` / `DE` / `繁中`), über `?lang=de|en|zh-TW`, in Hermes per `/concile lang de` oder per Umgebungsvariable `CONCILE_LANG=de`.

---

## Neu in 1.7.0

- **Zusammenarbeit:** Ein Agent kann Arbeit an einen anderen übergeben, während er noch schreibt. Für Live-Übergaben gibt es keine Obergrenze pro Sitzung mehr, und neue Räume starten ohne Rundenlimit. Stopp beendet einen Lauf weiterhin. Bestehende Räume behalten ihr gespeichertes Limit.
- **Zugriff in Worktrees:** Seats behalten die gewählten Zugriffsrechte. Ein Worktree trennt Dateien, ist aber keine Sandbox. [Sicherheit](SECURITY.md)
- **Ruhigerer Chat:** Alte Fortschrittshinweise verschwinden, sobald neuere Nachrichten folgen. Anfragen, Fehler und Rückfragen bleiben sichtbar.
- **Team-Vorlagen:** Über das Raummenü exportierst du Seats und Einstellungen ohne Verlauf und lokale Pfade.

Antigravity benötigt jetzt CLI 1.5.28 oder neuer. [Alle Änderungen](CHANGELOG.md#170--2027-01-03)

## Neu in 1.6.0

**Matt** kombiniert einfarbige Flächen in Bordeaux und Gold. **Metall** ergänzt Glanzkanten, eine lackierte Kopfzeile und geometrische Verzierungen. [Metall in den Raumeinstellungen ansehen](docs/images/room-metal.png). Beim Wechsel der Desktop-App bleibt das Raumdesign erhalten. System, Hell und Dunkel stellst du lokal ein.

Unter **Provider** prüfst du Sitze und Zugriffsrechte. Die Originalsymbole der Anbieter sind offline verfügbar. Seitenleiste, App-Icon und Plugins verwenden das gleiche Concile-Logo. [Bestehende Installation aktualisieren](docs/INSTALLATION.md#updating-the-desktop-plugins) oder [CLI-Kompatibilität prüfen](docs/PROVIDERS_AND_SLASH.md#cli-compatibility-checks).

## Suche, Export und weitere Werkzeuge

- **Volltextsuche:** `Ctrl+K` (`Cmd+K` unter macOS) oder der ⌕-Button durchsucht diesen Chat oder alle Chats, mit hervorgehobenen Ausschnitten; die Teilwortsuche findet auch Wörter in deutschen Komposita und chinesischem Text.
- **Raum-Export & -Import:** Einen Chat über das Raummenü als JSON-Dokument exportieren (in Teilstücken übertragen, sodass auch Hosts, die Tool-Ergebnisse auf 1 MiB begrenzen, Räume bis 8 MiB exportieren; Secrets werden maskiert); über die Seitenleiste (⇪) als neuen Raum **in Quarantäne** importieren: jeder Seat `read-only`, Autopilot aus, kein Arbeitsverzeichnis (du wählst eines), Lean-MCP-Profil.
- **Benachrichtigungen & Barrierefreiheit:** In-App-Hinweise (Toast und Screenreader), wenn ein Turn endet oder ein Seat auf dich wartet, optionale Browser-Benachrichtigungen über die Glocke (🔔) im Header; Landmarks, Live-Regionen, per Tastatur bedienbare Menüs, Tabs und Dialoge.
- **Kosten-Dashboard & Diff-Ansicht:** Das Diagrammsymbol in der Kopfzeile zeigt Antworten, Tokens und gemeldete Kosten pro Seat und pro Provider-Instanz; die Patch-Vorschau der Worktrees zeigt Diffs pro Datei, inline oder nebeneinander, und große Dateien müssen vor **Apply** geöffnet werden.
- **Provider-Instanzen:** Mehrere Instanzen pro Treiber (z. B. zwei Pi-Seats mit unterschiedlichen Einstellungen), **eigene ACP-Agents** (eigener Befehl und Argumente) und der **OpenAI-kompatible HTTP-Treiber** für llama.cpp, MLX, Ollama, vLLM oder gehostete `/v1`-APIs (Read-only-Seats). Secrets werden nur als Referenzen gespeichert (`env:NAME`, `keychain:SERVICE:ACCOUNT`); Umgebungsvariablen, über die Code eingeschleust werden könnte (z. B. `LD_PRELOAD`, `DYLD_*`, `NODE_OPTIONS`, `GIT_CONFIG_*`), werden abgelehnt.
- **Wiederholungen & Nutzungslimits:** Fehlgeschlagene Provider-Turns werden nach der Richtlinie der Instanz wiederholt (`openai_http`: 3 Versuche, `Retry-After` wird beachtet; CLI-Treiber: standardmäßig aus); der Autopilot stoppt bei einem vom Provider gemeldeten Nutzungslimit und nennt die Rücksetzzeit, sofern bekannt.
- **Datenbankpflege:** Versionierte Schema-Migrationen mit vorheriger automatischer Sicherung, `--backup`, `--maintenance [--vacuum]` und das optionale `--maintenance --reredact-events`, das die heutige Secret-Maskierung auf ältere gespeicherte Nachrichten anwendet.
- **Versionsanzeige:** Die Seitenleiste zeigt die laufende Concile-Version.

Alle Änderungen: **[CHANGELOG.md](CHANGELOG.md)**.

---

## Schnellinstallation

Es wird weder eine vorbefüllte Datenbank noch ein `pip install` benötigt — Concile legt beim ersten Start eine leere SQLite-WAL-Datenbank an und bringt das gebaute UI-Bundle bereits mit.

### 1. Repository klonen & Plugins installieren (update-sicher)

```bash
git clone https://github.com/SiaoZeng/concile.git concile
cd concile
chmod +x scripts/install.sh

# Für alle 4 Hosts installieren (Antigravity, Codex, Claude Desktop, Hermes)
./scripts/install.sh --all --no-build
```

Installation für einzelne Hosts:

```bash
./scripts/install.sh --antigravity --no-build   # Google Antigravity Desktop
./scripts/install.sh --codex --no-build         # ChatGPT / Codex Desktop (+ ~/.codex/config.toml)
./scripts/install.sh --claude --no-build        # Claude Desktop (SEP-1865 MCP App)
./scripts/install.sh --hermes --no-build        # Hermes Desktop & CLI (/concile & concile_open)
```

> **Hinweis:** Lass `--no-build` nur dann weg, wenn du Dateien in `ui/src/` angepasst und zuvor `npm --prefix ui install` ausgeführt hast.  
> Für manuelle MCP-JSON-Konfiguration, eigenes `CONCILE_DATA_DIR`, sichere Upgrades/Rollbacks und Fehlerbehebung siehe **[docs/INSTALLATION.md](docs/INSTALLATION.md)**.

### 2. Optional: Worker & lokale authentifizierte Web-UI

```bash
# Kanonischen Worker + authentifizierte Loopback-HTTP-Bridge starten (nur 127.0.0.1)
/usr/bin/python3 concile_server.py --worker --http --host 127.0.0.1 --port 8787 --data-dir ~/.concile

# Live-Status prüfen oder Worker vor einem Upgrade geordnet drainen
/usr/bin/python3 concile_server.py --status --data-dir ~/.concile
/usr/bin/python3 concile_server.py --drain --data-dir ~/.concile

# Verifizierte Sicherung (auch bei laufendem Worker); Wartung erfordert einen gestoppten Worker
/usr/bin/python3 concile_server.py --backup --data-dir ~/.concile
/usr/bin/python3 concile_server.py --maintenance --reredact-events --data-dir ~/.concile
```

Sicherung, Wiederherstellung, Wartung und Nach-Maskierung: [docs/INSTALLATION.md](docs/INSTALLATION.md#8-database-upgrades--backups).

Details zu `CONCILE_CODEX_MCP_ALLOWLIST`, `Lean / Full MCPs` und dem Raum-Modus `Parallel / Serial` findest du in [docs/INSTALLATION.md](docs/INSTALLATION.md#5-runtime-tuning-lean-mcp-diet--parallel-mode).

---

## Unterstützte Provider & Zugriffssteuerung

Neue Räume starten mit **`Turbo / Full-Access`**. Bestehende Räume behalten ihre gespeicherten Einstellungen. Ein Providerwechsel übernimmt die gewählte Zugriffsstufe. Kann der neue Provider sie laut Richtlinie nicht durchsetzen, bleibt der Seat gesperrt. Mehr Rechte erfordern einen separaten Schritt.

- **Antigravity (`agy` CLI):** Gemini 4 / Gemini Helium / Claude, `read-only` (Sandbox-Regeln für Stream-JSON und Live-Freigaben bei ACP unterscheiden sich), Turn-1 Warm-Streaming-Pool (`stream-json`, `turbo`), `--effort`, nativer `/goal`-Start (`workspace-edit` ohne Stdio-Approval-Bridge blockiert).
- **ChatGPT / Codex (`codex app-server`):** GPT-5.x / 6.x, Reasoning-Effort, nativer `/goal`-Lifecycle (saubere `usage_limited`-Lease-Freigabe bei Quota-Limits), `/compact`, `/review`, `/fork`, `/grill-me`, Live-`/steer`, Anhänge, Lean/Full MCP-Routing (`full-access`).
- **Claude Code (`claude` CLI):** [Automatische oder feste Modellversionen und Modell-ID pro Antwort](docs/PROVIDERS_AND_SLASH.md#claude-code-models), **verifiziertes `read-only`** (`--restricted --strict-mcp-config`), **verifizierte bidirektionale `workspace-edit`-Freigabebrücke**, `full-access`, nativer `/goal`-Start, `--max-budget-usd`, `--fork-session`.
- **Pi Coding Agent (`pi --mode rpc`):** **Verifiziertes `read-only`** (`--tools read,grep,find,ls --no-mcp --no-extensions`), persistenter RPC-Stream, natives Live-`/steer`, Warm-Pool mit LRU+TTL.
- **OpenCode / Antigravity / Hermes ACP (`* acp`):** ACP-v1-Sessions mit Capability-Gating, dynamischer Befehls-Discovery und Einmal-Freigaben (`session/request_permission`).
- **Hermes Agent (`hermes` CLI):** Optional mit Profilen & `--reasoning` (`full-access`).
- **Eigene ACP-Agents (`acp`-Instanz, Flavor `generic`):** jeder Agent mit Agent Client Protocol v1, den du mit eigenem Befehl startest (`full-access`).
- **OpenAI-kompatible HTTP-Endpunkte (`openai_http`):** lokale oder entfernte `/v1`-Chat-Completions-Server als Seats, mit gestreamten Antworten und Denkschritten; konstruktionsbedingt read-only (keine Tools), unverschlüsseltes `http` nur für Loopback, außer ausdrücklich erlaubt.

Vollständige Provider-Matrix, Provider-Instanzen, Wiederholungsrichtlinie und alle Slash-Familien: **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)**.

---

## Kernfunktionen

- **Vollständige Slash-Befehlsfamilien:**
  - Langlaufende Ziele: `/goal`, `/goal status|pause|resume|budget|clear`
  - Session & Verlauf: `/fork`, `/rewind [seq] [chat|files]`, `/clear`, `/compact`, `/btw`
  - Steuerung & Automation: `/steer`, `/schedule list|once|cron|pause|resume|delete`, `/review`, `/discuss`, `/stop`
  - Mit `@antigravity /steer <Hinweis>` steuerst du einen laufenden ACP-Turn. Ist Antigravity fertig, starte die nächste Antwort mit einer normalen Nachricht an `@antigravity`. Ein anderer aktiver Seat hält diesen Turn nicht offen.
  - Inspektion & Konfiguration: `/plan`, `/grill-me`, `/boost`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir`, `/worktree`, `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks`
  - Strukturierte Workflows: `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science`
- **Per-Seat Git-Worktree-Isolation:** Parallele Schreib-Seats arbeiten in isolierten detached Git-Worktrees auf demselben `base_commit` — inkl. SHA-256-verifiziertem `preview_patch` → `apply_patch` mit Drift-Schutz und sauberem Prunen.
- Nach **Stop** kannst du einen bestätigten Antigravity-Abbruch mit **Ab Checkpoint fortsetzen** freigeben. Schreibe anschließend eine normale Nachricht im selben Raum. [Wiederherstellung und vorgemerkte Hinweise](docs/PROVIDERS_AND_SLASH.md#recovering-after-stop).
- **Bidirektionale Freigaben, Cross-Room-Recovery & Verifier-Workflows:** Gehashte `pending_interactions` (`approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, `handover_confirm`) mit striktem Room-/Seat-/Policy-Scoping, raumübergreifenden `workspace_recovery_interactions`-Bannern für denselben Workspace, symmetrischem Single-/Parallel-Workspace-Fencing und Fail-Closed-Timeout.
- **Anhänge & Scheduler:** Composer-Anhänge bis `10 MiB` pro Datei sowie journalisierte Einmal- und Cron-Zeitpläne mit Budget- und Konfliktprüfung.

---

## Performance-Gates

| Kennzahl (Benchmark-Baseline von 1.3.0) | Wert |
|---|---:|
| Single-File-UI-Bundle (`ui/dist/concile.html`) | **`518.9 KiB`** (Budget `520 KiB`) |
| 2-Seat-Parallel-Turn, Overhead (Mock-Provider) | **`4,0 ms`** / `25` Schreibtransaktionen |
| 4-Seat-Parallel-Turn, Overhead (Mock-Provider) | **`7,8 ms`** / `46` Schreibtransaktionen |
| Autopilot, 2 Seats × 2 Runden | **`10,0 ms`** / `52` Schreibtransaktionen |
| Unveränderter `concile_app_state`-Poll | **`278 B`** |
| Leerlauf-Wakeups | **`0`** |

Gemessen auf einem Apple M5 Max mit Python 3.9; `tests/test_concile_bench.py` schlägt bei einer Regression über 10 % fehl (Zeiten über verschränkte A/B-Läufe). Gates und Modulübersicht: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md#9-performance-and-architecture-gates); Benchmark-Historie von v1.0.0: [docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md).

---

## Tests & Entwicklung

```bash
# Python 3.9+ Syntax- & Bytecode-Prüfung
/usr/bin/python3 -m compileall -q concile concile_server.py

npm --prefix ui ci
ui/node_modules/.bin/playwright install chromium

# Vollständige Testsuite ausführen (CI prüft Python 3.9 via uv, 3.12 & 3.13)
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q

# Single-File-UI nach Änderungen in ui/src/* neu bauen (Typprüfung + Build + Budgets)
npm --prefix ui run check

# Release-Version: eine Quelle (concile/__init__.py); aktualisiert alle Kopien, --check meldet Abweichungen
uv run --python 3.9 --no-project python scripts/bump_version.py --check
```

---

## Weiterführende Dokumentation

| Dokument | Inhalt |
|---|---|
| **[docs/GROUP-CHAT.md](docs/GROUP-CHAT.md)** | Gruppenchat, Rundenlimits, Autopilot-Pausen und Fortsetzung |
| **[docs/INSTALLATION.md](docs/INSTALLATION.md)** | Voraussetzungen, Installer-Optionen, manuelle MCP-Konfiguration, Lean-MCP-Tuning, HTTP-Auth, Upgrades & Troubleshooting |
| **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)** | Provider-Treiber und -Instanzen (eigene ACP-Agents, OpenAI-kompatibles HTTP), Secret-Referenzen, Wiederholungsrichtlinie, verifizierte Zugriffsmatrix, sämtliche Slash-Befehle, Worktrees & Workflows |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | Paketübersicht, Ablauf einer Anfrage, Autopilot-Koordinator, Stop-Semantik, Persistenz & Migrationen, Sicherheitsmodell, Performance-Gates |
| **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)** | Vollständiger v1.0.0-Release-, Performance- & Gate-Audit-Bericht mit Live-Benchmarks |
| **[CHANGELOG.md](CHANGELOG.md)** | Änderungshistorie und Release-Notes |
| **[CONTRIBUTING.md](CONTRIBUTING.md)** | Architektur-Invarianten, DAG-Regeln, Build- & PR-Checkliste |
| **[SECURITY.md](SECURITY.md)** | Bedrohungsmodell, CSP, Loopback-Auth, Worktree-Sicherheit & Schwachstellenmeldung |

---

## Lizenz

Veröffentlicht unter der **[MIT-Lizenz](LICENSE)**.
