# Concile SOTA · Opus-Review der Umsetzung durch Neon

**Stand** 28. November 2026 · **Reviewer** Claude Opus 5.5 (High) in Antigravity mit vier parallelen Opus-Prüfern (P0-A, P0-B, P1, P2/UI) · **Modus** nur Befunde, keine Codeänderung · **Urteil** NICHT ABNAHMEFÄHIG

Geprüft wurden die [Spec v2](concile-sota-spec-v2.md), der [Implementierungsplan](concile-sota-plan.md), das [RCA-Addendum](concile-sota-rca-hnet-review-sol.md), Neons [Abschlussbericht](concile-sota-validation.md), [Sols P0-Review](concile-sota-implementation-review-sol.md) mit I1–I11 und das vorhandene [Implementierungsreview](concile-sota-review-findings.md) mit F01–F20. Grundlage ist der aktuelle Quellstand ohne Git-Historie.

> [!IMPORTANT]
> Dieses Review hat der Nutzer direkt beauftragt. Es ersetzt **nicht** den im Plan (Zeile 46) vorgesehenen Schritt „Finalreview und Refactoring durch Opus“. Dort startet Neon einen gepinnten `agy --model claude-opus-5-5-high`-Kindprozess, der auch refaktoriert. Hier wurde nichts refaktoriert und keine Datei im Projekt geändert, außer dieser neuen Datei.

## Kurzfassung

- **Gates grün, Verträge rot.** Die volle Suite läuft unter Python 3.14 und unter 3.9.6 mit 175 Tests grün. Ein Test ist unter 3.9 zeitabhängig flaky. Der UI-Build ist bytegleich. Die Tests prüfen jedoch häufig Helfer oder von der Suite selbst modellierte Fakes statt der Produktpfade.
- **Bestehende Befunde.** Alle 20 Befunde F01–F20 sind bestätigt, F08 nur teilweise. Von I1–I11 sind I1–I5, I7 und I10 geschlossen. I6, I9 und I11 bleiben teilweise offen.
- **Neue Befunde.** 30 neue Befunde: 2 × P0, 10 × P1, 18 × P2. Am schwersten wiegen ein Claude-Workspace-Edit-Pfad, der an der echten CLI scheitert, und ein Fencing-Lease, das veraltete Owner durchlässt.
- **Abschlussbericht überzeichnet.** Der [Abschlussbericht](concile-sota-validation.md) meldet alle Phasen als „abgeschlossen“. Mehrere dort genannte Live-Nachweise stimmen mit der installierten CLI nicht überein (O01).

## 1. Frisch ausgeführte Gates

| Prüfung | Ergebnis |
| --- | --- |
| `uv run --with pytest pytest -q -p no:cacheprovider` | **175 passed** in 88,9 s. `uv` wählte dabei **Python 3.14**, nicht die Mindestversion. |
| Dieselbe Suite mit `--python 3.9` (Runtime-Vertrag) | **175 passed** in 95,0 s. Zuvor in einem `-x`-Lauf 1 failed, siehe O30. |
| `tests/test_concile_hermes.py` 3× unter 3.9 und 3× unter 3.14 | Unter 3.9 rot in 1 von 3 Läufen, unter 3.14 grün in 3 von 3. |
| `python3 -m compileall -q concile concile_server.py` (3.9.6) | Exit 0 |
| UI-Build in temporärer Kopie | Bytegleich mit `ui/dist/concile.html` (772.394 B, SHA-256 `fcb597002ec4…`) |
| i18n-Schlüssel | UI: 205 Schlüssel je Locale. Backend `_MESSAGES`: 87 je Locale. Viele Dispatch-Texte liegen außerhalb dieser Tabellen (F19). |

Die Gegenproben liegen in [scratch/](file:///Users/jan/.gemini/antigravity/brain/a8404be9-0283-4986-9f32-361def5007b0/scratch/) (`p0a/`, `p0b/`, `p1/`, `p2/`). Sie nutzen temporäre Datenbanken, Workspaces, Git-Repos und freie Ports, dazu Fake-Adapter und Fake-RPC. Es lief kein bezahlter Provider-Turn. Die einzigen echten CLI-Aufrufe waren `claude --help`/`--version`, ein Argument-Parse-Lauf mit leerem stdin und `strings` auf dem `agy`-Binary.

## 2. Status der vorhandenen Befunde

### F01–F20

| ID | Status | Neuer Beleg oder Zusatz |
| --- | --- | --- |
| F01 Proxy-Retry | **Bestätigt** | `p0b/probe_transport.py f01`: Der Fake-Worker empfängt denselben mutierenden `send` **2×**, der Proxy meldet Erfolg. [Proxy](../concile_server.py#L1395-L1401) · [WorkerError bei Timeout/Antwortverlust](../concile/worker.py#L752-L760) |
| F02 Goal-Controls ohne Session-Lease | **Bestätigt** | `p0b/probe_ledger.py f02`: Raum 2 sendet zwei `set_goal` auf `thr_shared`, obwohl Raum 1 die Session-Lease hält. Erst `run_turn` scheitert. |
| F03 Recovery-Leases | **Bestätigt, beide Richtungen** | (a) `release_owner_leases` hat keinen Produktaufrufer. `/goal resume` nach `resume_from_checkpoint` bleibt mit 0 Provider-Aufrufen hängen. (b) Nach ACK-Verlust gibt `finally` beide Leases frei, und ein regulärer Chat erreicht `thr_d1`, während das Ziel noch `needs_reconcile` ist. |
| F04 `workspace-edit` ohne Policy-Nachweis | **Bestätigt**, erweitert durch O01 und O08 | `set_access_all` macht aus einem fehlenden Modus weiterhin `full-access` ([L536](../concile_server.py#L536)). Codex `workspace-edit` gilt auch ohne Bridge als `enforceable=True`. |
| F05 Datei-Rewind | **Bestätigt** | Zusätzlich setzt der Rewind nur das kanonische Repo zurück. Seat-Worktrees bleiben unberührt. |
| F06 Worktree-Isolation im Dispatch | **Bestätigt**, erweitert durch O09 | |
| F07 Prune löscht ignorierte Dateien | **Bestätigt** | `p2/probe_p2.py` A: ignoriertes `secrets.env` und `build/` gelten als `clean=True`, werden entfernt und sind danach weg. Das UI-Prune hat keine Bestätigung. |
| F08 Compaction-Barriere | **Teilweise behoben** | `p0a/probe_codex_compact.py`: Ein einzelnes altes `turn/completed` mit eingebettetem Item gilt weiter als Erfolg. Bei umgekehrter Ereignisreihenfolge bricht der Pfad ab, statt auf beide Ereignisse zu warten. Ein fremdes `item/started` fängt die Turn-ID ein (Timeout nach 6 s). `cancel()` während der Compaction liefert `False`, der Fokus-Turn läuft trotzdem. Das Stop-Retry-Fenster beträgt 6 s ([L3021](../concile/orchestrator.py#L3021)), die Barriere wartet bis zu 120 s ([L1054](../concile/codex_adapter.py#L1054)). |
| F09 Hermes gibt Capability aus | **Bestätigt** | Zusätzlich steht `#cap=` kurz in der argv von `open` und damit in `ps`. `concile-http.log` entsteht mit der Default-umask. |
| F10 Interaktionen nicht an UI/Rechte gebunden | **Bestätigt** | `p1/probe_interactions.py`: Seat deaktiviert → Hash unverändert → `approve` erreicht den Provider. Seat entfernt → leerer Hash wird übersprungen. |
| F11 Scheduler-Grenzen | **Bestätigt** | `p1/probe_sched_slash.py`: `budget_tokens: 1` nach drei Cron-Ticks nie erreicht. Ein Einmaltermin ist nach `dispatch_error` trotzdem `completed`. |
| F12 Palette vs. Dispatch | **Bestätigt** | `validate_slash_dispatch` akzeptiert `/workspace:goal`, `/goal clear` und `/compact` auf einem Pi-Seat. ACP-Befehle von OpenCode landen unter dem Provider `acp`. |
| F13 Native Funktionen vom Produktpfad getrennt | **Bestätigt** | Der Claude-Formatter sendet `/goal …` und den Peer-Kontext („mark goal complete“) in **einem** `-p`-Text. Das ist zusätzlich ein D4-Risiko. `hermes_acp` fehlt in `VALID_PROVIDERS`. |
| F14 Workflows nicht ausgeführt | **Bestätigt** | Kein Produktaufrufer für `step_workflow`, `resume_workflow` oder `run_verifier`. Der Verifier akzeptiert `file:/nonexistent/path.py` als Beleg. Ein spätes Ergebnis überschreibt ein Cancel. |
| F15 Handover-Staging im App-State | **Bestätigt** | Ein Marker in `_staged_workspace_payload` erscheint vor der Bestätigung in der Erstellungsantwort und in `concile_app_state`. |
| F16 Anhänge enden bei der Ablage | **Bestätigt** | 2.000.000 B Body-Limit gegen 10 MiB in der UI. Der Send-Pfad liest keine Anhänge. |
| F17 Worktree-UI unvollständig | **Bestätigt** | Kein Apply-Button. `test_status` ist immer `{}`. Die Vorschau ist bei 8000 Zeichen abgeschnitten, der Hash deckt den ganzen Patch ab. |
| F18 H1/H2 ohne Produktpfad | **Bestätigt** | Tokens, Kosten und `user_actions_required` sind Literale in den Fixtures. H1 setzt `completed` direkt. Die H2-Gegenbeispiele stammen aus einer vom Test geschriebenen Lambda. |
| F19 Sprachparität | **Bestätigt, breiter als angegeben** | Etwa 38 englisch kodierte Notizen im Orchestrator ([L1177–1625](../concile/orchestrator.py#L1177-L1625)), dazu Scheduler-Notizen und Katalog-Begründungen, die die UI rendert. |
| F20 `/fork` | **Bestätigt** (Codeprüfung) | Schleife über `seat_configs` statt über Targets, `fork_thread`-Fehler werden verschluckt. |

### I1–I11

| ID | Status |
| --- | --- |
| I1 Zielauswahl | Geschlossen. Die Restlücke steht in O06. |
| I2 Budgetparser | Geschlossen (inf, nan, 1e-7, überlange Werte, Duplikate, Aliase). |
| I3 Escape | Geschlossen. Der AGY-Formatter lehnt `/goal --` vor jedem Event ab. |
| I4 SessionResumeError | Geschlossen (Codeprüfung). |
| I5 ACK-Verlust | Geschlossen. Das Ergebnis ist jeweils `outcome_unknown`. |
| I6 Fencing | **Teilweise offen**: F02, O02, O25. |
| I7 Zustell-Cursor | Weitgehend geschlossen. Die Restlücke steht in O20. |
| I8 AGY-Slash-Expansion | Geschlossen (argv-Probe). |
| I9 Fehlertransparenz/Stop | **Teilweise offen**: O06 (`/stop @codex`) und O18. |
| I10 Clear/Discard | Für Codex geschlossen. AGY- und Claude-Ziele werden ohne Provider-Lifecycle `cancelled` (F13). |
| I11 Effektive Policy | **Teilweise offen**: O01, O08, O13, O29 und F04. |

## 3. Neue Befunde

Die Prioritäten bezeichnen die Auswirkung. P0 blockiert die Abnahme, P1 ist eine wesentliche Vertragsabweichung, P2 ist ein Funktions-, Härtungs- oder Nachweismangel.

### P0 · Abnahmeblocker

#### O01 · Claude `workspace-edit` scheitert an der echten CLI und meldet falschen Shell-Schutz

**Anforderungen** D3, P0-A3, P1-C1 · Plan A.3/C.1

Mit aktiver Bridge übergibt der Adapter `--permission-prompts stdio` ([claude_adapter.py#L329-L330](../concile/claude_adapter.py#L329-L330)). Das ist der Produktstandard: [concile_server.py#L1290](../concile_server.py#L1290) startet Claude mit `approval_bridge_enabled=True`. Die installierte `claude 2.1.330`, dieselbe Version wie im Abschlussbericht, erlaubt laut `claude --help` nur `host` und `none`. Der Aufruf endet mit `argument 'stdio' is invalid. Allowed choices are host, none.`

Neue Räume legen Claude standardmäßig mit `workspace-edit` an ([event_log.py Defaults](../concile/event_log.py#L81-L126)). Damit scheitert jeder Claude-Turn im Standardpfad beim Argument-Parsing. Gleichzeitig meldet die Policy `effective=workspace-edit, enforceable=True, blocks_shell=True` ([claude_adapter.py#L164-L174](../concile/claude_adapter.py#L164-L174)).

`blocks_shell=True` stimmt auch unabhängig vom Flag nicht. `workspace-edit` läuft ohne `--restricted`, lokale `permissions.allow` wie `Bash(*)` greifen, und Shell kann über die Bridge freigegeben werden. Der Wert landet in `external_effects` und beeinflusst damit die Recovery ([orchestrator.py#L2326-L2336](../concile/orchestrator.py#L2326-L2336)).

Die zugehörigen Tests verwenden einen Fake-`claude`, der genau `stdio` verlangt ([test_concile_interactions.py#L221-L243](../tests/test_concile_interactions.py#L221-L243), [L659–708](../tests/test_concile_interactions.py#L659-L708)). Der Abschlussbericht übernimmt die Behauptung ([validation#L35](concile-sota-validation.md#L35), [#L69](concile-sota-validation.md#L69)).

#### O02 · Fencing-Generation ist nicht monoton, ignoriert Ablauf und prüft außerhalb der Schreibtransaktion

**Anforderungen** R1, P0-B2, Spec §3.1 Fencing-Regel

- **ABA.** `release_lease` löscht die Zeile ([execution_ledger.py#L521-L528](../concile/execution_ledger.py#L521-L528)). Ein neuer Erwerb legt sie mit `generation=1` wieder an ([L397–418](../concile/execution_ledger.py#L397-L418)). Ein veralteter Owner mit Generation 1 passiert damit den Fence des neuen Owners.
- **Kein Ablauf.** `_assert_fence_locked` prüft `expires_at` nicht. `heartbeat_lease` belebt eine abgelaufene Lease wieder ([L494–512](../concile/execution_ledger.py#L494-L512)).
- **TOCTOU.** Schreibpfade für `seat_sessions`, Events, Zustell-Quittung und `update_run_seat` prüfen den Fence in einer Lesetransaktion und schreiben in einer zweiten ([orchestrator.py#L2297-L2316](../concile/orchestrator.py#L2297-L2316), [L2551–2620](../concile/orchestrator.py#L2551-L2620)).

**Beleg** `p0b/probe_ledger.py misc`: „gen before/after release+reacquire: 1 1 · stale fence of run_a ACCEPTED for run_b's lease (ABA) · assert_fence on EXPIRED lease: accepted · heartbeat on expired lease resurrected it“.

Die Spec verlangt ausdrücklich: „Ein veralteter Owner darf keine Statusänderungen mehr persistieren.“ Zusammen mit O22 (`--standalone` ohne Owner-Lock) ist ein zweiter Schreiber realistisch.

### P1 · Wesentliche Abweichungen

#### O03 · Geplante Prompts laufen als Slash-Befehle und eskalieren Rechte unbeaufsichtigt

**Anforderungen** S4, P1-C3, D3

`_dispatch_scheduled_job` übergibt `sched.prompt` an `send_message`, und `send_message` parst Slash-Befehle ([orchestrator.py#L393-L400](../concile/orchestrator.py#L393-L400)). `_check_schedule_policy` prüft vorher nur den aktuellen Modus ([L366–380](../concile/orchestrator.py#L366-L380)).

**Beleg** `p1/probe_sched_slash.py`, selbst nachgestellt: „[sched-escalation] → claude access_mode now: full-access“ und „[sched-add-dir] extra_dirs: ['/']“. Ebenso unbeaufsichtigt erreichbar sind `/plan off`, `/clear`, `/stop` und `/schedule`. Das widerspricht „`full-access` erfordert bewusste Wahl“ und der Rechteprüfung zum Triggerzeitpunkt.

#### O04 · `/add-dir` erweitert die wirksame Grenze, ohne Policy oder Hash zu ändern

**Anforderungen** P1-C1, D3 · verwandt mit F10, eigener Mechanismus

`add_room_dir` akzeptiert jedes existierende Verzeichnis, auch `/` ([event_log.py#L1067-L1074](../concile/event_log.py#L1067-L1074)). `extra_dirs` fließt in zwei Pfade:

- Claude `--add-dir` unter `acceptEdits`, das dort Edits automatisch annimmt ([orchestrator.py#L2466](../concile/orchestrator.py#L2466), [claude_adapter.py#L310-L312](../concile/claude_adapter.py#L310-L312)).
- Die zulässigen Verzeichnisse für `upload_attachment` per `file_path` ([concile_server.py#L635-L643](../concile_server.py#L635-L643)).

**Beleg** Nach `/add-dir /` ließ sich eine Datei außerhalb des Workspace hochladen, und ihre Vorschau wurde angezeigt. Der Policy-Hash blieb `9827…` → `9827…`.

#### O05 · Ein in der Queue gestopptes Ziel bleibt als Zombie `created` und sperrt neue Ziele

**Anforderungen** P0-A1/A4, D2

Die Rückgaben für Cancel in der Queue und Cancel vor dem Lease-Erwerb ([orchestrator.py#L2155-L2186](../concile/orchestrator.py#L2155-L2186)) überführen weder Ziel noch Attempt in einen Endzustand. Der Fehlerpfad tut das nur bei `seat_lease is not None` ([L2715](../concile/orchestrator.py#L2715)).

**Beleg** `p0a/probe_dispatch.py`: „goal run status: cancelled | goal status: created“, Attempt bleibt `reserved`. Danach scheitert `new /goal` mit „An open goal (… status `created`) already exists“. `/goal resume` akzeptiert ein Ziel im Status `created` ([L1862–1876](../concile/orchestrator.py#L1862-L1876)).

#### O06 · Mentions, die sich nicht auflösen lassen oder nur einen Providernamen nennen, fallen auf alle Seats zurück

**Anforderungen** D2, P0-A1, P0-A4 · Restlücke zu I1/I9

`parse_mentions` fällt ohne Treffer auf alle aktiven Seats zurück ([orchestrator.py#L72-L149](../concile/orchestrator.py#L72-L149)). `/goal` übernimmt das Ergebnis für führende Mentions ([L1754–1755](../concile/orchestrator.py#L1754-L1755)). Die `/stop`-Gültigkeitsprüfung sucht auch in Handle und Provider, die Auflösung danach aber nicht ([L1686–1707](../concile/orchestrator.py#L1686-L1707)).

**Beleg** `p0a/probe_dispatch.py`:

- `'@nonexistent /goal refactor module' → dispatched to ['reviewer']`
- `'@hermes /goal …' → ['reviewer']`
- `/stop @codex` → `stop_room_run seat_handles = ['reviewer', 'writer']`

Ein explizites, aber nicht auflösbares Ziel muss abgewiesen werden. Hier wird stattdessen ein dauerhaftes Ziel auf einem nicht genannten Seat angelegt, oder ein gezielter Stop trifft den ganzen Raum.

#### O07 · Workspace-Anker übersehen ignorierte Pfade, und Stop nach mutierendem Send gilt als sauber

**Anforderungen** P0-B5, R4

- Der Git-Status läuft ohne `--ignored` ([workspace_evidence.py#L128](../concile/workspace_evidence.py#L128)).
- Der Nicht-Git-Walk überspringt still `build`, `dist`, `node_modules`, `.venv` und weitere Ordner ([L27–41](../concile/workspace_evidence.py#L27-L41), [L222](../concile/workspace_evidence.py#L222)).
- In keinem der beiden Fälle wird `coverage_incomplete` gesetzt.

**Beleg** `p0b/probe_ledger.py anchor`: Mutationen in `build/` und `node_modules/` (Nicht-Git) sowie in git-ignorierten `.env` und `out/` ergeben jeweils `{'changed': False, 'coverage_incomplete': False}`.

Zusätzlich wird ein abgebrochener oder unterbrochener Seat mit `mutating_sent=True` ohne beobachteten Diff als Attempt `cancelled`/`interrupted` geführt und das Ziel als `interrupted` ([orchestrator.py#L2731-L2756](../concile/orchestrator.py#L2731-L2756)). Codex `TurnCancelledError` setzt nie `outcome_unknown` ([codex_adapter.py#L1648-L1654](../concile/codex_adapter.py#L1648-L1654)). `/goal resume` akzeptiert das ohne Reconcile. Die Spec verlangt bei ungeklärtem Schreibausgang dagegen `needs_reconcile`.

#### O08 · Adapter melden Modi als durchsetzbar, ohne die D3-Grenzen nachzuweisen

**Anforderungen** D3, P0-A3, P1-C4 · erweitert F04

- **Pi `workspace-edit`.** Nur `--tools read,edit,write,… --no-mcp`, ohne Workspace-Pfadgrenze, ohne Approval-Bridge und ohne `--no-extensions`. Trotzdem `blocks_shell` und `blocks_mcp_mutations` ([pi_adapter.py#L134-L144](../concile/pi_adapter.py#L134-L144)).
- **OpenCode und `hermes_acp` `read-only`.** Gelten als `enforceable` mit allen `blocks_*=True` ([acp_adapter.py#L200-L212](../concile/acp_adapter.py#L200-L212)). Ohne Sandbox hängt das davon ab, dass der Agent kooperativ `request_permission` sendet. *Unverifiziert:* Die Default-Permission-Konfiguration von OpenCode fragt möglicherweise nicht nach.
- **Defaults.** Neue Räume legen Codex und Claude unabhängig von Nachweis und Bridge-Zustand mit `workspace-edit` an ([event_log.py#L81-L126](../concile/event_log.py#L81-L126)). Der Plan (A.3/C.1) wollte diesen Default erst nach Nachweis je Seat umschalten.
- **UI.** `create_room` kopiert `seat_configs` und `default_access_mode` des aktuellen Raums, auch `full-access` ([main.ts#L1000-L1002](../ui/src/main.ts#L1000-L1002)).

#### O09 · Worktree-Bindung geht verloren, und der Writer läuft mit `workspace-edit` im kanonischen Repo

**Anforderung** P2-E1 · erweitert F06

`worktree_path` liegt in der `seat_sessions`-Zeile. Diese Zeile wird an vier Stellen gelöscht:

- `reset_sessions`
- `update_room` mit Workspace-Wechsel
- `/clear`
- der automatische `SessionResumeError`-Pfad

Belege: [event_log.py#L1321-L1337](../concile/event_log.py#L1321-L1337), [orchestrator.py#L1278-L1281](../concile/orchestrator.py#L1278-L1281), [L2532](../concile/orchestrator.py#L2532). `rooms.worktree_enabled` bleibt danach 1, und der Dispatch fällt ohne Warnung auf den Raum-Workspace zurück ([L2358–2367](../concile/orchestrator.py#L2358-L2367)).

**Beleg** `p2/probe_p2.py` C: Turn 1 läuft in `…/worktrees/room_x/codex`. Nach dem Reset läuft Turn 2 in `…/repoC` mit `workspace-edit`, obwohl der Worktree noch existiert.

#### O10 · `/plan` weicht vom Katalog ab, blockiert Codex und eskaliert bei `off`

**Anforderungen** P1-C2/C3

Der Katalog führt `/plan` für Codex als `prompt_template`. Der Dispatch setzt aber `access_mode=read-only` ([orchestrator.py#L1285-L1298](../concile/orchestrator.py#L1285-L1298)). Für Codex ist dieser Modus `unavailable`, der Seat ist damit blockiert. `/plan off` setzt immer `workspace-edit`, statt den vorherigen Modus wiederherzustellen. Aus einem `read-only`-Seat wird so ohne Rückfrage ein schreibender Seat.

**Beleg** `p1/probe_sched_slash.py`: „codex access after /plan on: read-only effective: unavailable blocked: True“.

#### O11 · Fehlerpfad für Ledger-Übergänge liegt vollständig in `except Exception: pass`

**Anforderungen** P0-B4/B5, Fail-Closed · verwandt mit F03

Der Block [orchestrator.py#L2715-L2778](../concile/orchestrator.py#L2715-L2778) umfasst Anker-Erfassung, Attempt → `outcome_unknown`, Ziel → `needs_reconcile` und das Anlegen der Reconcile-Interaktion. Jede Ausnahme in diesem Block wird verworfen, zum Beispiel Fence, `StaleOwner`, SQLite busy oder ein Anker-Fehler. Danach bleibt der Attempt `running`, das Ziel bleibt `active`, und `finally` gibt die Leases frei.

Ein konkreter Auslöser wurde nicht reproduziert. Das ist ein Befund aus der Codeprüfung. Weitere sicherheitsrelevante Stellen mit verschluckten Ausnahmen:

- [L411](../concile/orchestrator.py#L411): Ein Bridge-Toggle-Fehler wird verworfen, das Flag wechselt trotzdem.
- [L1980](../concile/orchestrator.py#L1980): Ein Fehler beim Anlegen des Workflows wird verschluckt.

#### O12 · Interaktionen aus dem vorherigen Worker-Lauf lassen sich nach Neustart als `approve` beantworten

**Anforderung** P1-C1 (Reconnect, Audit)

`close()` weckt die Waiter mit `deny`, storniert aber die DB-Zeilen nicht ([orchestrator.py#L3869-L3881](../concile/orchestrator.py#L3869-L3881)). Nach einem Neustart bleiben die Zeilen bis zum TTL `pending`.

**Beleg** `p1/probe_interactions.py` [orphan]: Die Interaktion wird ohne Provider-Waiter `resolved` mit „Decision recorded: `approve`“.

`expected_policy_hash` ist außerdem tautologisch. Die UI sendet den gespeicherten Hash zurück ([main.ts#L2263](../ui/src/main.ts#L2263)), und der Orchestrator fällt auf den gebundenen Hash zurück ([L3534](../concile/orchestrator.py#L3534)).

### P2 · Funktions-, Härtungs- und Nachweislücken

| ID | Befund | Anforderung | Beleg |
| --- | --- | --- | --- |
| O13 | **AGY-Rollback-Toggle macht `workspace-edit` scheinbar durchsetzbar.** Nach `set_interactive_approvals_enabled(False→True)` meldet `resolve_agy_access_policy` `enforceable=True` mit `agy_accept_edits_bridged`. `AgyAdapter.run_turn` hat aber keinen Permission-Callback. Derzeit nur über die interne API erreichbar, ohne Server- oder UI-Aufrufer. | D3, I11 | [agy_adapter.py#L96-L123](../concile/agy_adapter.py#L96-L123) · [orchestrator.py#L402-L411](../concile/orchestrator.py#L402-L411) · `p0a/probe_dispatch.py` E |
| O14 | **Session-Cookie lässt sich ohne Origin wiederverwenden und ist nicht an den Port gebunden.** Browser senden Cookies an jeden Port von 127.0.0.1 (RFC 6265 §8.5). `_is_loopback_origin('')` gibt True zurück. Ein abgegriffenes Cookie erlaubt 12 h lang Zugriff auf die Tool-API. Mehrere Worker auf verschiedenen Ports überschreiben gegenseitig ihr Cookie. | D6, P0-B2 | [concile_server.py#L934-L936](../concile_server.py#L934-L936), [L1152](../concile_server.py#L1152) · `p0b/probe_cookie.py`: Replay ohne Origin, `create_room` → 200 |
| O15 | **Der stdio-Proxy leitet Owner-Methoden ungefiltert weiter**: `worker/shutdown`, `worker/drain`, `worker/ensure_http`, `auth/mint_capability`. Jeder MCP-Host kann den gemeinsamen Worker ohne Drain beenden. Eine geminte Capability landet im MCP-stdout. | D1, D6 | [worker.py#L584-L616](../concile/worker.py#L584-L616) · `p0b/probe_transport.py ctl` |
| O16 | **Der Handshake läuft nur beim Proxy-Start.** Jede UDS-Verbindung ist danach ein unauthentifizierter Einzelrequest. Nach einem Worker-Neustart dispatcht ein alter Proxy an einen inkompatiblen Worker (Probe: Proto-2-Worker, `isError=False`). Die Spec verlangt die Prüfung „vor jedem Tool-Dispatch“. | D1 | [worker.py#L739-L765](../concile/worker.py#L739-L765) · `probe_transport.py hs` |
| O17 | **`request_dedup` hängt fest.** Eine Validierung nach der Reservierung oder ein `/stop` lassen den Eintrag `reserved` ohne Run zurück. Ein Retry mit derselben ID meldet dann einen deduplizierten No-op. `cleanup_expired_dedup` hat keinen Aufrufer. | R2 | [orchestrator.py#L1643-L1737](../concile/orchestrator.py#L1643-L1737) · [execution_ledger.py#L1035-L1049](../concile/execution_ledger.py#L1035-L1049) · `p0a/probe_dispatch.py` D |
| O18 | **Terminale Fehlerhinweise ohne Teiltext fehlen in `discuss`/`critique`.** Der Filter verlangt `partial_checkpoint is True`. | RCA-Addendum Punkt 2 | [event_log.py#L760-L763](../concile/event_log.py#L760-L763), [L2072–2081](../concile/event_log.py#L2072-L2081) · Probe F |
| O19 | **`interrupted` zählt im Gruppenstatus als `error`.** Ein vom Nutzer ausgelöstes Codex-`interrupted` macht die ganze Gruppe zu `error`. | P0-A2 | [orchestrator.py#L2806-L2816](../concile/orchestrator.py#L2806-L2816) · Probe H |
| O20 | **Die Projektion nimmt nur die neuesten 12 ungesehenen Events.** Ältere Events kommen später und außer Reihenfolge, bei Dauerverkehr möglicherweise nie. Kürzt `truncate_text` die Projektion, können Events quittiert werden, die nie zugestellt wurden. | I7, RCA Punkt 3 | [event_log.py#L2094-L2100](../concile/event_log.py#L2094-L2100), [L2158](../concile/event_log.py#L2158) (Codeprüfung) |
| O21 | **Drain-Lücken.** `steer_codex`, `copy_room`, `reconcile_goals` und `resolve_interaction` sind nicht gesperrt. `concile_open` kann während Drain Räume anlegen. `worker/shutdown` wartet nicht auf laufende Runs. | D6 | [concile_server.py#L412-L429](../concile_server.py#L412-L429), [L307–313](../concile_server.py#L307-L313) |
| O22 | **`--standalone` hält kein Owner-Lock.** Die Prüfung läuft einmalig, ein später gestarteter Worker wird zweiter Owner. | D1, Plan B.3 | [concile_server.py#L1350-L1362](../concile_server.py#L1350-L1362) · `probe_transport.py sa` |
| O23 | **Migration und Zustandsautomat.** `_ensure_schema` läuft per `executescript`/`ALTER` im Autocommit statt in `BEGIN IMMEDIATE`. Es gibt keine CHECK-Constraints. `transition_goal` und `update_request` haben keinen Übergangsguard, `terminal → active` ist möglich. | Spec §3, §6 | [event_log.py#L630-L657](../concile/event_log.py#L630-L657) · [execution_ledger.py#L665-L756](../concile/execution_ledger.py#L665-L756) |
| O24 | **Patch-Apply übernimmt gestagte Symlinks.** Nur untracked Symlinks werden abgewiesen. `git diff --binary` enthält gestagte Einträge mit Modus 120000, und `git apply` legt im kanonischen Repo einen Symlink nach außen an. Die UI kennzeichnet Symlinks nicht. | P2-E1 | [worktree_manager.py#L649-L669](../concile/worktree_manager.py#L649-L669), [L981](../concile/worktree_manager.py#L981) · `p2/probe_p2.py` B |
| O25 | **Der `codex exec`-Fallback für Nicht-Goal-Turns** nach einem App-Server-Fehler vor dem Send umgeht `on_session_bound`, die Session-Lease und das `on_mutating_send`-Journal. | R1, P0-B1 | [codex_adapter.py#L1655-L1681](../concile/codex_adapter.py#L1655-L1681) (Codeprüfung) |
| O26 | **IDs ohne Raumbindung.** `workflow_action` (get, pause, cancel, export, create_handover) und `schedule_action`/`/schedule` (pause, resume, delete) suchen die ID über alle Räume hinweg. Ein Request aus Raum A hat einen Workflow und einen Zeitplan in Raum B gelesen bzw. storniert und gelöscht. | P2-E2, P1-C3 | [concile_server.py#L734-L792](../concile_server.py#L734-L792) · [scheduler.py#L804-L852](../concile/scheduler.py#L804-L852) · `p2` E, `p1` [cross-room] |
| O27 | **Handover-Rechteprüfung ist fail-open.** Der Server übernimmt eine vom Client gelieferte `target_policy`. Existiert der Ziel-Seat nicht, entfällt die Live-Policy-Prüfung. Probe: Seat `ghost`, Provider `pi`, `full-access` → `approved: True`, Bundle mit `workspace_payload`. Wird P1, sobald ein Konsument das Bundle verarbeitet. | D2, P2-E2 | [concile_server.py#L746](../concile_server.py#L746) · [orchestrator.py#L3841-L3858](../concile/orchestrator.py#L3841-L3858) · [workflows.py#L1378-L1390](../concile/workflows.py#L1378-L1390) |
| O28 | **Workflow-Zustände ohne Compare-and-Swap, Budgets ungeprüft.** `cancel_workflow` akzeptiert Endzustände (`completed → cancelled`). `step_workflow` und `run_verifier` schreiben aus veralteten Snapshots. Das Builder-Budget wird nur aufsummiert. Das Verifier-Budget beruht auf Selbstauskunft. | P2-E2, S4 | [workflows.py#L562-L580](../concile/workflows.py#L562-L580), [L771–800](../concile/workflows.py#L771-L800), [L923](../concile/workflows.py#L923), [L981–989](../concile/workflows.py#L981-L989) |
| O29 | **Testvalidität.** Der AGY-Read-only-Test mit „permissivem Profil“ modelliert seine eigene Permission-Engine. Er belegt nur, dass die Flags übergeben werden. Die Deny-Liste nennt die Tooltypen `create_file`, `delete_file` und `browser` aus dem Binary nicht. Ob diese unter `write_file(...)` fallen, ist ungeprüft. Gleiches Muster beim Claude-Fake in O01. | I11, P0-A3 | [test_concile_p0_rca_fixes.py#L760-L834](../tests/test_concile_p0_rca_fixes.py#L760-L834) · [agy_adapter.py#L38-L44](../concile/agy_adapter.py#L38-L44) |
| O30 | **Flaky Test unter dem Runtime-Vertrag.** `test_hermes_cancel_timeout_and_session_not_found` nutzt `timeout=1` mit `#!{sys.executable}`. Unter 3.9 reicht der Interpreterstart nicht immer, rot in 2 von 4 Läufen. | Plan §Arbeitsvertrag | [test_concile_hermes.py#L78-L101](../tests/test_concile_hermes.py#L78-L101) |

**Weitere kleinere Beobachtungen.** Jede wurde von genau einem Prüfer gemeldet:

- **Health-Endpunkt.** Ein unauthentifiziertes `GET /health` liefert `data_dir` (Home-Pfad), pid und `boot_id` ([L1110–1122](../concile_server.py#L1110-L1122)).
- **ACP.** `protocolVersion` wird nicht validiert, die Probe akzeptierte Version 2 ([acp_adapter.py#L820-L845](../concile/acp_adapter.py#L820-L845)). Ein gemeinsamer `AcpClient` pro Provider beendet bei Moduswechsel oder Idle-Timeout fremde Sessions. Nach einem Respawn beginnt `_next_id` wieder bei 1.
- **Workspace-Skills.** Sie erscheinen als `prompt_template`, aber niemand liest `SKILL.md`. Gesendet wird nur roh `/name` ([slash_commands.py#L857-L865](../concile/slash_commands.py#L857-L865)).
- **`/compact`.** Hat `is_control=False` und fällt bei Claude, OpenCode, Pi und Hermes auf eine Prompt-Vorlage zurück. Das widerspricht P1-C2: „Kontrollbefehle fallen nie auf Prompt-Vorlagen zurück.“
- **Cron.** Die Kombination aus Tag-im-Monat und Wochentag weicht von Vixie-Cron ab (`*/2` gilt nicht als Wildcard, [scheduler.py#L284-L285](../concile/scheduler.py#L284-L285)). `policy_blocked` und `budget_limited` sind faktisch terminal.
- **Redaktion.** `password=…` und `postgres://u:pw@…` bleiben unredigiert ([redaction.py#L39](../concile/redaction.py#L39)). Freitextantworten werden vor der Zustellung redigiert, was Elicitations nach Secrets bricht.
- **Anhänge.**
  - Die UI fällt auf `application/octet-stream` zurück, und dieser MIME-Typ übersteuert die Endungserkennung. Dadurch werden `.md`, `.log` und `.csv` abgewiesen.
  - Die Vorschau wird serverseitig HTML-escaped und dann per `textContent` gesetzt, also doppelt escaped.
  - `add_from_path` prüft Symlinks nur an der letzten Pfadkomponente (*TOCTOU auf Zwischenverzeichnisse spekulativ*).
- **Deaktivierte Seats.** Explizite Targets erreichen auch deaktivierte Seats (Codeprüfung, [orchestrator.py#L1750](../concile/orchestrator.py#L1750)).
- **Worktree-UI.** Prune löscht mit einem Klick, ohne Bestätigung und ohne Liste der betroffenen Pfade.

## 4. Abschlussbericht und Prozess

- **Phasen als „abgeschlossen“ gemeldet** ([validation#L3](concile-sota-validation.md#L3)). Das hält weder F01–F20 noch O01–O12 stand.
- **Live-Nachweise.** Der Claude-Nachweis `--permission-prompts stdio` ([#L69](concile-sota-validation.md#L69)) widerspricht der installierten CLI (O01). Die ACP-Konformität beschränkt sich auf `initialize`-Handshakes. Authentifizierte Neustarttests pro nativ ausgeliefertem Harness (Spec §6.2) fehlen. Das gilt auch für Codex-Daemon-Reattach, das der Adapter ehrlich als deaktiviert führt.
- **Traceability.** Der Bericht führt die ID `P1-C5` ([#L39](concile-sota-validation.md#L39)), die Spec kennt nur `P1-C1`–`P1-C4`.
- **Testumgebung.** Der Bericht nennt die Python-Version nicht. `uv run` wählt ohne `--python` hier Python 3.14 und prüft damit nicht den Mindestvertrag 3.9 (siehe O30).
- **Review-Kette.** Sols Gates nach P1 und P2, das Opus-Finalreview mit Refactoring und Neons Abschlussreview sind auf Nutzerwunsch ausgelassen und dokumentiert ([#L117-L118](concile-sota-validation.md#L117-L118)). Die Abnahmesequenz aus Plan Zeilen 43–47 ist damit offen.
- **Codegesundheit** als Hinweis für einen späteren Refactoring-Auftrag:
  - `send_message` umfasst etwa 1231 Zeilen (verschachtelt `_execute` mit etwa 744 und `_run_seat` mit etwa 695 Zeilen).
  - `_tool_app_dispatch` hat etwa 386 Zeilen mit 22 `if action ==`-Zweigen.
  - Projektweit gibt es 165 `except Exception`, davon etwa 101 mit `pass`.
  - Folgende Produkt-APIs haben nur Testaufrufer: `step_workflow`, `resume_workflow`, `run_verifier`, `add_remediation_step`, `record_test_status`, `AgyAdapter.run_warm_turn`.

## 5. Ohne Befund geprüft

- **Schema §3.1.** Alle Tabellen, Spalten, Typen und Defaults sind vorhanden. Eine erneute Migration ist idempotent.
- **Capability-Pfad (D6).**
  - Die Capability wird nur über UDS gemint, als SHA-256 gespeichert, ist einmalig nutzbar, hat ein TTL von 5–300 s und ist an die `boot_id` gebunden.
  - `#cap` wird vor dem ersten Fetch per `replaceState` entfernt. Weder `localStorage` noch `sessionStorage` werden genutzt.
  - Exakte Origin- und Host-Prüfung, nur JSON als Content-Type, CSP und `no-referrer`. JSON-Antworten sind `no-store`.
- **UDS.** Verzeichnis 0700, Socket 0600 (umask vor `bind`), Symlinks und fremde Owner werden abgewiesen, `flock` sichert den Single Owner. Ein inkompatibler Worker wird nicht beendet.
- **Request-Dedup.** Reservierung in `BEGIN IMMEDIATE`, gleiche oder abweichende Payload wird korrekt unterschieden, der Raum-Scope gilt. Das TTL löscht nur Endzustände.
- **`pending_interactions`.** Einmalige Auflösung per `UPDATE … WHERE status='pending'`, der Ablauf ist fail-closed. `reconcile_confirm` ist serverseitig an Revision und Anker gebunden. `discard_goal` ändert keine Dateien.
- **Session-Bindung und Recovery.** Codex ruft `on_session_bound` vor `thread/goal/set` und `turn/start` auf (P0-B1). Stufe 3 ist konservativ. Reattach ist ehrlich deaktiviert.
- **Workspace-Evidenz.** Gespeichert werden nur Hashes und redigierte Pfade.
- **Slash- und Goal-Parser.** Typisiertes `/goal` funktioniert. `/goal reset the flaky test` startet ein Ziel und löst nie `clear` aus. Die Single-Seat-Prüfung läuft vor Event und Provider-Aufruf.
- **AGY.** Kein `--dangerously-skip-permissions` in `workspace-edit`. Gewöhnlicher Chat läuft mit `--disable-slash-commands`.
- **Zustellung und Steering.** `finish_run`-Checkpoints sind atomar und dedupliziert. Codex-Steering übergibt stets `expectedTurnId`.
- **Scheduler.** Der Claim ist atomar. `coalesce_one` macht aus 6 verpassten Intervallen 1 Lauf, `skip_missed` funktioniert.
- **Anhänge (Basis).** 0700/0600, Magic-Bytes-Prüfung, Quota, SHA-Deduplikation, Kaskade beim Löschen eines Raums.
- **Worktrees (Basis).** Pfad-Containment, `git` nur mit Argumentlisten, Drift-Prüfungen vor `apply`, kein `--force` beim Prune.
- **UI.** Kein XSS-Pfad gefunden: Markdown escaped, nur `http`/`https`/`mailto`, Bilder als Chips, Karten per `textContent`.
- **D4.** Kein SQL-Pfad schreibt `objective` oder `acceptance_criteria`.
- **Python 3.9.** Alle Module haben `from __future__ import annotations`. Keine Laufzeit-Syntax jenseits von 3.9.
