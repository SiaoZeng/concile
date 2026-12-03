<div align="center">

# Concile v1.1.0

**Eigenständiger Multi-Provider-KI-Gruppenchat & Konsens-Arbeitsbereich**  
für **Google Antigravity**, **ChatGPT / Codex Desktop**, **Claude Desktop** und **Hermes Desktop / CLI**

[![Version](https://img.shields.io/badge/Version-1.1.0-1A73E8)](#)
[![Lizenz: MIT](https://img.shields.io/badge/Lizenz-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B%20nur%20Stdlib-3776AB)](#)
[![Protokoll](https://img.shields.io/badge/MCP%20Apps-SEP--1865-00A86B)](#)
[![UI-Bundle](https://img.shields.io/badge/UI--Bundle-392.1%20KiB%20CSP--sicher-orange)](docs/RELEASE_v1.0.0.md)
[![Tests](https://img.shields.io/badge/Tests-363%20bestanden-brightgreen)](#tests--entwicklung)

<p>
  <a href="README.md">English</a> ·
  <strong>🌐 Deutsch</strong> ·
  <a href="README.zh-TW.md">繁體中文（台灣）</a>
</p>

</div>

---

## Überblick

Mit **Concile** arbeitest du mit **Antigravity**, **ChatGPT / Codex**, **Claude Code**, **Pi Coding Agent**, **OpenCode (ACP)**, **Antigravity-/Hermes-ACP** und **Hermes Agent** gleichzeitig in einem gemeinsamen, synchronisierten Gruppenchat direkt auf deinem lokalen Projektverzeichnis.

- **Echter paralleler Multi-Seat-Konsens:** Eine Nachricht oder ein Slash-Befehl startet alle aktivierten Seats **standardmäßig parallel** (pro Raum optional auf `Serial` umschaltbar) — jeder Seat sieht den gemeinsamen Verlauf, reagiert auf `@seat` oder führt strukturierte `/discuss`-Peer-Diskussionen mit Widerspruchserkennung.
- **Single-Layer Anti-Recursion & Lean MCP-Diät:** `concile` MCP läuft ausschließlich auf der Host-Ebene (`CONCILE_CHILD_SEAT=1` verhindert rekursive Child-Server), und Räume starten im schnellen `Lean MCPs`-Profil (pro Raum auf `Full MCPs` umschaltbar) inkl. 1-Klick-Effort-Wahl & `/compact`-Kontextanzeige.
- **Host-übergreifend synchronisiert:** Alle Desktop-Clients teilen sich eine lokale SQLite-WAL-Datenbank (`~/.concile/concile.db`, wird beim ersten Start sauber neu angelegt) über einen langlebigen, benutzerprivaten Worker (`~/.concile/run/worker.sock`, Rechte `0700`/`0600`).
- **Keine externen Python-Laufzeitabhängigkeiten:** Läuft vollständig auf der **Python 3.9+ Standardbibliothek** und liefert ein vorgebautes, netzwerkfreies Single-File-UI-Bundle (`ui/dist/concile.html`, `392.1 KiB`, strikte CSP `default-src 'none'`).
- **Concile Autopilot & natives Auto-Compact:** Optionale autonome Konsens-/Abschluss-Schleifen (`concile/autopilot.py`) sowie native automatische Kontext-Komprimierung für lange Multi-Seat-Sitzungen.
- **Live-Mehrsprachigkeit (`EN` / `DE` / `zh-TW`):** Sofort umschaltbar im Header (`🌐 EN` / `🌐 DE` / `🌐 繁中`), über `?lang=de|en|zh-TW`, in Hermes per `/concile lang de` oder per Umgebungsvariable `CONCILE_LANG=de`.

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
```

Details zu `CONCILE_CODEX_MCP_ALLOWLIST`, `Lean / Full MCPs` und dem Raum-Modus `Parallel / Serial` findest du in [docs/INSTALLATION.md](docs/INSTALLATION.md#5-runtime-tuning-lean-mcp-diet--parallel-mode).

---

## Unterstützte Provider & Zugriffssteuerung

Concile folgt dem **Fail-Closed-Prinzip**: Neue Räume starten sofort einsatzbereit im Modus **`Turbo / Full-Access`** (bestehende Räume behalten ihre gespeicherten Einstellungen). Beim Wechsel auf `read-only` oder `workspace-edit` bleiben Provider ohne nachweisbar durchsetzbare Sandbox-Grenze gesperrt — inkl. **1-Klick-Wechsel-Button** und **Auto-Heal beim Provider-Wechsel**.

- **Antigravity (`agy` CLI):** Gemini 4 / Claude, **verifiziertes `read-only`** (`--sandbox --settings`-Deny-Regeln), Turn-1 Warm-Streaming-Pool (`stream-json`, `turbo`), `--effort`, nativer `/goal`-Start (`workspace-edit` ohne Stdio-Approval-Bridge blockiert).
- **ChatGPT / Codex (`codex app-server`):** GPT-5.x / 6.x, Reasoning-Effort, nativer `/goal`-Lifecycle (saubere `usage_limited`-Lease-Freigabe bei Quota-Limits), `/compact`, `/review`, `/fork`, `/grill-me`, Live-`/steer`, Anhänge, Lean/Full MCP-Routing (`full-access`).
- **Claude Code (`claude` CLI):** Opus / Sonnet / Haiku, **verifiziertes `read-only`** (`--restricted --strict-mcp-config`), **verifizierte bidirektionale `workspace-edit`-Freigabebrücke**, `full-access`, nativer `/goal`-Start, `--max-budget-usd`, `--fork-session`.
- **Pi Coding Agent (`pi --mode rpc`):** **Verifiziertes `read-only`** (`--tools read,grep,find,ls --no-mcp --no-extensions`), persistenter RPC-Stream, natives Live-`/steer`, Warm-Pool mit LRU+TTL.
- **OpenCode / Antigravity / Hermes ACP (`* acp`):** ACP-v1-Sessions mit Capability-Gating, dynamischer Befehls-Discovery und Einmal-Freigaben (`session/request_permission`).
- **Hermes Agent (`hermes` CLI):** Optional mit Profilen & `--reasoning` (`full-access`).

Vollständige Provider-Matrix und alle Slash-Familien: **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)**.

---

## Kernfunktionen

- **Vollständige Slash-Befehlsfamilien:**
  - Langlaufende Ziele: `/goal`, `/goal status|pause|resume|budget|clear`
  - Session & Verlauf: `/fork`, `/rewind [seq] [chat|files]`, `/clear`, `/compact`, `/btw`
  - Steuerung & Automation: `/steer`, `/schedule list|once|cron|pause|resume|delete`, `/review`, `/discuss`, `/stop`
  - Inspektion & Konfiguration: `/plan`, `/grill-me`, `/boost`, `/diff`, `/context`, `/usage`, `/tasks`, `/add-dir`, `/worktree`, `/model`, `/effort`, `/mode`, `/skills`, `/agents`, `/mcp`, `/hooks`
  - Strukturierte Workflows: `/teamwork`, `/swarm`, `/research`, `/brainstorm`, `/learn`, `/alien-science`
- **Per-Seat Git-Worktree-Isolation:** Parallele Schreib-Seats arbeiten in isolierten detached Git-Worktrees auf demselben `base_commit` — inkl. SHA-256-verifiziertem `preview_patch` → `apply_patch` mit Drift-Schutz und sauberem Prunen.
- **Bidirektionale Freigaben, Cross-Room-Recovery & Verifier-Workflows:** Gehashte `pending_interactions` (`approval`, `user_input`, `reconcile_confirm`, `rewind_confirm`, `handover_confirm`) mit striktem Room-/Seat-/Policy-Scoping, raumübergreifenden `workspace_recovery_interactions`-Bannern für denselben Workspace, symmetrischem Single-/Parallel-Workspace-Fencing und Fail-Closed-Timeout.
- **Anhänge & Scheduler:** Composer-Anhänge bis `10 MiB` pro Datei sowie journalisierte Einmal- und Cron-Zeitpläne mit Budget- und Konfliktprüfung.

---

## Performance- & Architektur-Highlights (v1.0.1)

| Kennzahl | Vorher | Concile v1.0.1 | Verbesserung |
|---|---:|---:|---:|
| Single-File UI-Bundle (`ui/dist/concile.html`) | `759.1 KiB` | **`392.1 KiB`** | **-48,3 %** |
| UI npm-Abhängigkeiten | `103` Pakete | **`6` Pakete** (`0` Vulns) | **-97 Pakete** |
| 2-Seat Parallel-Turn Overhead (Mock Steady-State) | `65,4 ms` / `63` Txns | **`1,73 ms`** / **`17` Write-Txns** | **-97,4 % Overhead** |
| Inkrementeller `concile_app_state`-Poll | `25.4 KiB` | **`3.7 KiB`** (`1.25 ms`) | **-85,4 %** |
| Unchanged `concile_app_state`-Poll | Voll-Snapshot | **`302 B`** (`0.93 ms`) | **-99,9 %** |
| Kompakter `concile_app_catalog` (warm) | `230.2 KiB` | **`149.4 KiB`** (`11.34 ms`) | **-35,1 %** |
| SQLite Hot-Query `TEMP B-TREE`s | 4 Tabellen | **`0`** (5 Composite-Indizes) | **100 % indexiert** |
| Modul-Architektur | Monolithen (`4,6k–5,3k LOC`) | **19 UI- + 42 Python-Module** | **0 Zyklen** |

Ausführlicher Bericht inkl. der unabhängigen Gate-Audits: **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)**.

---

## Tests & Entwicklung

```bash
# Python 3.9+ Syntax- & Bytecode-Prüfung
/usr/bin/python3 -m compileall -q concile concile_server.py

# Vollständige Testsuite ausführen (363 Tests — CI prüft Python 3.9 via uv, 3.12 & 3.13)
uv run --python 3.9 --no-project --with pytest pytest -W error::pytest.PytestUnhandledThreadExceptionWarning tests/ -q

# Single-File-UI nach Änderungen in ui/src/* neu bauen
npm --prefix ui install
npm --prefix ui run build
```

---

## Weiterführende Dokumentation

| Dokument | Inhalt |
|---|---|
| **[docs/INSTALLATION.md](docs/INSTALLATION.md)** | Voraussetzungen, Installer-Optionen, manuelle MCP-Konfiguration, Lean-MCP-Tuning, HTTP-Auth, Upgrades & Troubleshooting |
| **[docs/PROVIDERS_AND_SLASH.md](docs/PROVIDERS_AND_SLASH.md)** | Alle 8 Provider-Transporte, verifizierte Zugriffsmatrix, sämtliche Slash-Befehle, Worktrees & Workflows |
| **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** | Systemtopologie, UDS-v2-Worker, SQLite-WAL-Speicher, 19-Modul-UI-DAG & 42-Modul-Python-DAG |
| **[docs/RELEASE_v1.0.0.md](docs/RELEASE_v1.0.0.md)** | Vollständiger v1.0.0-Release-, Performance- & Gate-Audit-Bericht mit Live-Benchmarks |
| **[CHANGELOG.md](CHANGELOG.md)** | Änderungshistorie und Release-Notes |
| **[CONTRIBUTING.md](CONTRIBUTING.md)** | Architektur-Invarianten, DAG-Regeln, Build- & PR-Checkliste |
| **[SECURITY.md](SECURITY.md)** | Bedrohungsmodell, CSP, Loopback-Auth, Worktree-Sicherheit & Schwachstellenmeldung |

---

## Lizenz

Veröffentlicht unter der **[MIT-Lizenz](LICENSE)**.
