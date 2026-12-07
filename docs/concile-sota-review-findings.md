# Concile SOTA · Implementierungsreview

## Ergebnis der Nachprüfung vom 28. und 29. November 2026

Alle 20 Befunde haben am Ausgangsstand einen belegbaren Kern. Die Gegenproben zu F08, F17 und F18 grenzen seine Reichweite ein. Die Korrekturen betreffen den Weg von Browser, Hermes oder MCP über den Worker und SQLite bis zum Provider-Transport. Die anschließende Live-Abnahme bestätigte den Codex-Daemon-Reattach und authentifizierte Kaltstarts aller acht Provider-Transporte. Beim Vergleich unter gleichem Modellbudget erreichte die Worktree-Variante den für H2 festgelegten Vorteil auf diesen drei Aufgaben nicht. Die ursprünglichen Befunde samt damaligen Quellenangaben stehen am Ende dieses Dokuments. [Spec v2](concile-sota-spec-v2.md) · [Implementierungsplan](concile-sota-plan.md) · [RCA-Addendum](concile-sota-rca-hnet-review-sol.md)

### Ausführung, Recovery und Rechte

| ID | Gegenprobe und Ergebnis am korrigierten Stand |
| --- | --- |
| F01 | **Bestätigt.** Bei verlorenem ACK liest der MCP-Proxy die gespeicherte Quittung. Die UI behält die ID derselben Aktion über einen Reload. Der laufende Run ist über seine ursprüngliche ID auffindbar. Eine erneut zugestellte Mutation erzeugt keinen zweiten Run. [Transport- und Recoverytests](../tests/test_concile_recovery.py) |
| F02 | **Bestätigt.** Eine von einem anderen Raum gehaltene Session verhindert den ersten verändernden Provideraufruf. Budget, Pause, Resume und Clear prüfen dieselbe kanonische Lease wie reguläre Turns. [Recoverytests](../tests/test_concile_recovery.py) |
| F03 | **Bestätigt.** Nach unklarem Ausgang bleiben Folge-Turns gesperrt. Die UI-Bestätigung startet auf Wunsch genau einen Folgeversuch unter der ursprünglichen Goal-ID. Veraltete Generationen und bereits verwendete Bestätigungen werden abgefangen. [Ledger](../concile/execution_ledger.py) · [Crash- und Transporttests](../tests/test_concile_recovery.py) |
| F04 | **Bestätigt.** Ein fehlender Zugriffsmodus wird abgewiesen. Codex, AGY und generisches ACP sperren eingeschränkte Modi ohne belegte Werkzeuggrenze. Pi bietet einen begrenzten Lesezugriff. Claude begrenzt die verfügbaren Tools und bindet Workspace-Freigaben an den Host. Die aktiven Provider neuer Räume bleiben erhalten. [Policy-Regressionen](../tests/test_concile_p0_rca_fixes.py) · [Providerübersicht](../README.md) |
| F05 | **Bestätigt.** Datei-Rewind braucht eine beim Zielereignis aufgezeichnete, saubere Git-Basis. Die Bestätigung prüft den angezeigten Patch und begrenzt die Wiederherstellung auf den Workspace. Bei Drift oder fehlender Basis bleibt der Verlauf erhalten beziehungsweise steht nur Chat-Rewind zur Auswahl. Eine außerhalb des Workspace gestagte Datei bleibt erhalten. [Rewind-Gegenproben](../tests/test_concile_p1_integration.py) |
| F06 | **Bestätigt.** Der Provider erhält das tatsächliche Arbeitsverzeichnis seines Seats. Die Zuordnung übersteht das Zurücksetzen der Session. Gleichzeitige Schreibzugriffe aus getrennten Sends oder Räumen teilen die Sperre für denselben Workspace. Außerhalb von Git gibt es einen expliziten Writer. [Integrationstests](../tests/test_concile_p1_integration.py) · [Worktree-Tests](../tests/test_concile_worktrees.py) |
| F07 | **Bestätigt.** Ein ignorierter Nutzerpfad verhindert das Prunen. Eigentum, Wurzelpfad und Worktree-Zustand werden vor dem Entfernen geprüft. Die Gegenproben enthalten auch verknüpfte und fremde Pfade. [Worktree-Tests](../tests/test_concile_worktrees.py) |
| F08 | **Präzisiert und korrigiert.** Der Adapter verfolgte bereits Compaction-Ereignisse. Er akzeptierte einen zu frühen oder fremden Turn-Abschluss. Der Fokus-Turn wartet jetzt auf das passende Compaction-Item und danach den erfolgreichen Abschluss desselben Turns. Stop vor und nach Registrierung verhindert den Fokusaufruf. [Codex-Protokolltests](../tests/test_concile_codex.py) |
| F09 | **Bestätigt.** Hermes übergibt die einmalige Capability ausschließlich über die Standardeingabe an den lokalen Browser-Launcher. Die Gegenprobe prüft Toolresultat, Fehler und Prozessargumente. Ein abweichender Worker oder HTTP-Endpunkt verhindert die Übergabe. [Hermes-Tests](../tests/test_concile_i18n.py) · [HTTP-/UDS-Tests](../tests/test_concile_worker.py) |
| F10 | **Bestätigt.** Antworten und Freigaben werden gegen aktuelle Seat-Rechte, zusätzliche Verzeichnisse, Provider-Anfrage und wartenden Aufrufer geprüft. Das Browserformular übermittelt mehrere Fragen separat mit ID und gefordertem Antworttyp. Ein Neustart macht eine verwaiste Provideranfrage unzustellbar. [Interaktionstests](../tests/test_concile_interactions.py) · [UI](../ui/src/main.ts) |

### Produktfunktionen und Nachweise

| ID | Gegenprobe und Ergebnis am korrigierten Stand |
| --- | --- |
| F11 | **Bestätigt.** Ausführungs-ID, Run und Journal verbinden Claim, Neustart und Abschluss. Zeitgrenzen werden im Lauf durchgesetzt, unterstützte USD-Grenzen dem Provider übergeben. Ein unkontrollierbares Token- oder Kostenlimit sperrt den Start. Die Gegenproben prüfen auch Rechteentzug in der Warteschlange und bereits beim Provider vorhandene Termine. [Scheduler-Tests](../tests/test_concile_scheduler.py) |
| F12 | **Bestätigt.** Die Palette und die Ausführung verwenden dieselbe aufgelöste Capability des Ziel-Seats. Eine neue ACP-Kommandoliste ersetzt die vorherige Liste der betreffenden Session. Codex-Skills und AGY-Agents werden in die produktive Discovery einbezogen. Codex-`/grill-me` prüft die Unterstützung des Planmodus und verlangt eine tatsächlich beantwortete strukturierte Rückfrage. [Interview-Gegenproben](../tests/test_concile_interactions.py) [Katalog- und Dispatch-Tests](../tests/test_concile_p1_integration.py) |
| F13 | **Bestätigt.** AGY-Folgeturns laufen über den warmen Transport, Hermes ACP ist auswählbar, Claude erhält beim nativen Goal nur den autorisierten Zieltext. Ein erfolgreicher Prozess-Exit ohne bestätigten Goal-Endstatus führt zum Abgleich. AGY bietet Goal-Start und Status an. Für natives Resume, Pause und Clear fehlt weiterhin ein bestätigter Vertrag. [Adapterintegration](../tests/test_concile_p1_integration.py) · [Möglichkeiten je Provider](../README.md) |
| F14 | **Bestätigt.** Die Workflow-Slash-Befehle treiben persistierte Builder- und Verifier-Schritte an. Beim Resume werden abgeschlossene Schritte übersprungen. Jeder Builder-Schritt braucht einen im eigenen Workspace auflösbaren Dateibeleg. Jede ausdrücklich referenzierte Datei muss existieren. Der unabhängige, lesende Verifier bewertet unter eigenem Budget, ob die Belege die Kriterien erfüllen. Die Existenzprüfung allein belegt die sachliche Richtigkeit einer Behauptung nicht. Ein verspätetes Resultat hebt einen Abbruch nicht auf. [Workflow-Tests](../tests/test_concile_workflows.py) · [Produktpfad](../tests/test_concile_p1_integration.py) |
| F15 | **Bestätigt.** Vor der Bestätigung liefern Erstellungsantwort und App-State nur die freigegebenen Metadaten. Eine bestätigte Übergabe prüft aktuelle Policy und Ziel-Session. Der neue Provider kann das tatsächliche Goal mit derselben ID fortsetzen. Fremde Leases und veraltete Bestätigungen verhindern die Übernahme. [Handover-Tests](../tests/test_concile_workflows.py) · [MCP-Integration](../tests/test_concile_p1_integration.py) |
| F16 | **Bestätigt.** UI und MCP akzeptieren die dokumentierten 10 MiB pro Datei. Die Auswahl gilt je Nachricht. Freigegebene Text- und Bildanhänge erreichen die ausgewählten Codex-Seats als native Turn-Eingaben. Andere Empfänger und nicht sendbare Formate werden vor der Zustellung abgewiesen. Der Pfadimport prüft Verzeichnis- und Dateiidentität sowie gelesene Größe. [Anhangstests](../tests/test_concile_attachments.py) · [Codex-Adapter](../concile/codex_adapter.py) |
| F17 | **Präzisiert und korrigiert.** Der serverseitige Hashvergleich war vorhanden. Die UI zeigt jetzt den aus der Ausführung gemeldeten Teststatus zur geprüften Patch-Version und bestätigt Basis-Commit und Hash. Im Browser wurde ein inzwischen geänderter Patch abgelehnt und eine neue Vorschau erfolgreich übernommen. [Worktree-Manager](../concile/worktree_manager.py) · [UI](../ui/src/main.ts) |
| F18 | **Präzisiert und korrigiert.** Die ursprünglichen Fixtures führten reale Git- und SQLite-Operationen aus. Ihre Abschluss-, Verbrauchs- und Gegenbeispielmetriken trugen das Urteil nicht. H1 erreicht nach Prozessabbruch den geprüften Zielzustand mit **einer Nutzeraktion und null Doppelmutationen**. In H2 scheitern **zwei einzeln ausgeführte Gegenbeispiele** auf dem verworfenen Patch und bestehen auf dem übernommenen Patch. Token und Kosten der Offline-Provider bleiben unbekannt. In der vorab festgelegten Live-Serie lag die offene Diskussion mit sechs gegenüber vier reproduzierten Fehlerklassen vorn. [Ereignisse und Kontrollen](concile-sota-validation.md#5-alien-science-evaluation-p2-e3-offline-fixture-evidenz) · [Ausführbare Evaluation](../tests/test_concile_workflow_eval.py) |
| F19 | **Bestätigt.** Worktree und Rewind speichern sichtbar lokalisierte Raumereignisse. Scheduler-, Kontext-, Handover- und UI-Texte verwenden die Sprachkataloge. Katalog, Eingabefehler, Anhangsquittungen und der vollständige Git-Patch-Dispatch wurden für Deutsch, Englisch und Taiwan-Mandarin geprüft. Technische Originalausgaben der Provider können ihre eigene Sprache verwenden. [Sprachtests](../tests/test_concile_i18n.py) |
| F20 | **Bestätigt.** Ein adressierter Fork verzweigt die gewählten Seats und protokolliert Teilerfolge. Codex bindet den Kind-Thread beim Fork, Claude die eigene Session beim ersten regulären Kind-Turn mit `--resume --fork-session`. Ein nativer Fehler ist im Kindraum sichtbar. [Fork-Integration](../tests/test_concile_p1_integration.py) |

### Weitere im Review korrigierte Fehler

- Ein konkurrierender Worker konnte Recovery ausführen, bevor er seine Eigentümerschaft geklärt hatte. Der Prozess erwirbt die Sperre vor dem Öffnen der Datenbank und führt den Startup-Abgleich vor HTTP und Scheduler aus. Private Steueraufrufe prüfen Datenverzeichnis und Protokollversion beim tatsächlichen Dispatch. Hermes speichert die Sprache ebenfalls über den kompatiblen Worker. [Worker-Tests](../tests/test_concile_worker.py) · [Recovery-Tests](../tests/test_concile_recovery.py)
- Ein fälliger Zeitplan konnte beim Drain am Dispatch des Workers vorbeilaufen. Scheduler und manuelle Starts verwenden jetzt dieselbe Sperre. Der Drain wartet auf bereits angenommene Einreichungen. Offene Freigaben bleiben beantwortbar, und Shutdown meldet weiter aktive Runs. Ein während des Drains fälliger Termin bleibt für den nächsten Worker erhalten. [Drain-Gegenproben](../tests/test_concile_worker.py) · [Termin über Neustart](../tests/test_concile_scheduler.py)
- Browser-Cookies gelten hostweit über Portgrenzen. Die API verlangt deshalb zusätzlich zum portbenannten Cookie einen separat im autorisierten Tab gespeicherten Nachweis, den passenden Host und Origin. Ein Worker-Neustart entwertet die Sitzung. [HTTP- und UDS-Tests](../tests/test_concile_worker.py)
- Eine unbekannte, mehrdeutige oder deaktivierte Adresse konnte eine Nachricht an weitere Seats routen. Der Server lehnt eine unklare Adressierung vor der Zustellung ab. Bei der Wiederaufnahme zählt der Kontext-Cursor nur Nachrichten, die tatsächlich im begrenzten Prompt standen. Ein terminaler Fehler ist auch ohne Teiltext sichtbar. Fehlende Kostentelemetrie bleibt unbekannt. [Server-Tests](../tests/test_concile_server.py) · [Kontext-Regressionen](../tests/test_concile_p0_rca_fixes.py)

### Abnahmenachweise vor der Live- und Driftprüfung

| Prüfung | Beobachtung |
| --- | --- |
| Ausgangsstand | 175 Tests bestanden vor den Korrekturen. |
| Python 3.9.6 und 3.14.10 | Jeweils **249 Tests bestanden** (79,56 s unter 3.9.6, 75,33 s unter 3.14.10). Der Lauf umfasst unter anderem die fünf Recovery-Szenarien A–E, Scheduler, Providerverträge, echte Git-Operationen und Workflowfortsetzung. |
| Build | Der normale UI-Build und der Build aus einer separaten Quellkopie lieferten dieselben 771.037 Bytes. SHA-256 `a62a40f18ba4de2c30a6a0f50901dc6823970919e64cc3cf20eaf15711a7bdfb`. |
| Unveränderte Vorgaben | Die SHA-256-Werte von Spec v2, Plan und RCA-Addendum entsprechen den freigegebenen Referenzen. |

Die zusätzlichen Regressionen prüfen das vorher fehlende Verhalten über öffentliche Einstiegspunkte. Ein realer Chromium-Prozess öffnete die gebaute UI über die UDS-Capability, lud einen Anhang von 10 MiB hoch und las nach dem Reload die persistierte Antwort. Der kontrollierte Codex-Prozess prüfte alle 10.485.760 Byte am Eingang von `turn/start`. Separate Browser-Gegenproben deckten die Mehrfragen-Karte und den Worktree-Apply mit zwischenzeitlicher Drift ab.

Codex CLI 0.171.0 akzeptierte im temporären Offline-Profil den Interview-Start im Planmodus, die Rückstellung des Standardmodus und den anschließenden Interrupt. Die Auswertung beantworteter Mehrfachfragen wurde über kontrollierte Protokollereignisse geprüft. Der isolierte Standalone-Server beantwortete über stdio die MCP-Initialisierung, die Toolliste und das Öffnen der Anwendung.

Eine vom Originalcode v0.4.1 erzeugte SQLite-Datenbank ließ sich zweimal mit dem neuen Stand öffnen. Raumrechte, Verlauf und externe Thread-ID blieben erhalten. Es entstanden keine nachträglichen Goals. SQLite meldete intakte Daten und gültige Fremdschlüssel.

### Live-Abnahme am 28. November 2026

**Codex-Daemon-Reattach.** Ein eigener Codex-App-Server 0.171.0 führte einen authentifizierten Goal-Turn aus. Nach dem journalisierten Start wurde der erste Concile-Worker mit `SIGKILL` beendet. Der neue Worker öffnete dieselbe Datenbank, band sich an denselben privaten Unix-Socket und beobachtete den ursprünglichen Turn bis zum Abschluss. Im Abschlusslauf stimmten Thread, Turn, Attempt und Run überein. Es gab einen Provider-Turn. Der Provider meldete `complete`, alle drei lokalen Zustände lauteten `completed`. Diese Probe deckt den Worker-Ausfall bei weiterlaufendem Daemon ab. Der separate stdio-Kaltstart prüfte den Austausch des Providerprozesses. [Live-Test](../scripts/live_codex_reattach.py) [Note: script removed in 1.0.1 together with the Codex daemon socket.] · [Laufdaten](evidence/provider-restarts-2026-11-28.json) · [Einrichtung und Rollback](../README.md#codex-daemon-für-laufende-goals)

**Authentifizierte Kaltstarts.** Jeder der acht Transporte musste nach dem Ende des ersten Prozesses in derselben Session eine zufällige Kennung zurückgeben. Der zweite Prompt enthielt die Kennung nicht. Die Versionsangaben bezeichnen die tatsächlich getesteten Installationen.

| Transport | Version | Geprüfter Zugang und Ergebnis |
| --- | --- | --- |
| Codex stdio | 0.171.0 | ChatGPT-Konto, GPT-6.2-Sol. Zwei Prozesse meldeten ihren Accounttyp und lieferten die erwarteten Antworten. |
| Antigravity Print und Warm | 1.5.19 | Gemini. Drei beendete Prozesse, gleiche Conversation-ID, zwei korrekte Erinnerungen. Das leere Profil verlangte eine Anmeldung. |
| Claude Code | 2.1.330 | Vorhandener privater Qwen-Zugang über Anthropic Messages. Ohne Credential HTTP 401, mit Credential korrekte Erinnerung. Für diesen Endpoint war `CLAUDE_CODE_EFFORT_LEVEL=unset` erforderlich. Das direkte Anthropic-Konto war abgemeldet. |
| Hermes CLI | 0.23.0 | Vorhandenes OpenAI-Codex-Profil. Sowohl die beiden CLIs als auch die beiden zugehörigen Gateways wurden separat beendet. Concile öffnete seine SQLite-Datenbank erneut. |
| Pi RPC | 1.6.0 | Privater Qwen-Zugang im temporären Pi-Profil. Der separat geprüfte Pi-Standardzugang zu OpenAI Codex schlug beim OAuth-Refresh mit HTTP 401 fehl. |
| Antigravity ACP | 1.5.19 | Gemini, gleiche ACP-Session nach Prozesswechsel. Das Profil ohne Anmeldung wurde abgewiesen. |
| Hermes ACP | CLI 0.23.0, Agent 0.22.5 | Bestätigte Modellauswahl für den angemeldeten OpenAI-Codex-Zugang. Beide Turns endeten regulär. |
| OpenCode ACP | 2.3.2 | Privater Qwen-Zugang, anonyme Inferenz erhielt HTTP 401. Auch das öffentliche Standardmodell bestand die Erinnerungsprobe. Ein OpenCode-Cloudkonto war dort nicht registriert. |

Für die alternativen Routen wurden ausschließlich vorhandene Zugänge und temporäre Testkonfigurationen verwendet. [Sanitisierte Ergebnisse](evidence/provider-restarts-2026-11-28.json) · [Native CLIs](../scripts/live_restart_native.py) · [Pi und Hermes](../scripts/live_restart_pi_hermes.py) · [ACP](../scripts/live_restart_acp.py) · [OpenCode mit privatem Provider](../scripts/live_restart_opencode_backend.py) · [Codex stdio](../scripts/live_restart_codex.py)

**H2 bei gleichem Modellbudget.** Drei Aufgaben, zwei Varianten und jeweils drei native Modellaufrufe einschließlich Prüfer ergaben 18 Antworten desselben Qwen-Modells. Der Server begrenzte jeden Aufruf auf 6.144 Eingabe- und 640 Ausgabetokens. Damit standen beiden Varianten pro Aufgabe höchstens 20.352 Tokens zur Verfügung. Alle Eingaben blieben unter dem Limit. Sechs Antworten der offenen Diskussion erreichten ihr Ausgabelimit. Ein Geldpreis des privaten Endpunkts ist unbekannt.

| Reproduzierte Fehlerklassen | Kapazitätsrechnung | Uhrzeiten | Rundung | Summe | Tatsächliche Eingabe / Ausgabe |
| --- | ---: | ---: | ---: | ---: | ---: |
| Offene Diskussion | 2 | 2 | 2 | 6 | 8.181 / 5.383 Tokens |
| Worktrees mit unabhängigem Verifier | 2 | 0 | 2 | 4 | 12.839 / 2.882 Tokens |

H2 hätte eine höhere Gesamtsumme und Gewinne in mindestens zwei der drei Aufgaben verlangt. Die paarweisen Differenzen betrugen 0, −2 und 0. Der Verifier genehmigte alle drei Ergebnisse. Die gespeicherten positiven Gegenbeispiele lassen sich einzeln mit der fehlerhaften und der korrekten Berechnung prüfen. Die vollständigen Modellausgaben dieser ersten Serie wurden mit den temporären Sitzungen entfernt. Für die Null bei den Uhrzeiten ist nur der damalige Ausgang des vorab festgelegten Parsers dokumentiert. Die Aussage gilt für diese Aufgaben, dieses Modell und dieses Bewertungsverfahren. [Vorabprotokoll](evidence/h2-live-protocol.json) · [Budgetkalibrierung](evidence/h2-live-calibration.json) · [Ergebnis pro Aufruf und Gegenbeispiel](evidence/h2-live-2026-11-28.json)

### Replikation und unabhängige Gegenprüfung

Die zweite Serie verwendete dieselben drei Aufgaben, Modellroute, Seed, Tokenlimits, Bewertungsregeln und denselben Driver. Alle 18 für die Bewertung verwendeten Antworten liegen redigiert mit Prüfsumme vor. Ein unabhängiger Subagent bewertete sie mit einem eigenen Parser und eigener Referenzrechnung. [Volltextarchiv](evidence/h2-live-replication-2026-11-28.json) · [Offline-Replay](../scripts/live_h2_replication.py)

| Replikation nach registrierter Syntax | Kapazitätsrechnung | Uhrzeiten | Rundung | Summe | Eingabe / Ausgabe | Ausgaben am Limit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Offene Diskussion | 2 | 2 | 1 | 5 | 8.185 / 5.653 Tokens | 6 |
| Worktrees mit unabhängigem Verifier | 2 | 2 | 0 | 4 | 11.518 / 3.231 Tokens | 1 |

Diese Zahlen beschreiben die Antworten. Die Replikation hat **kein formales H2-Ergebnis**. Bei den Uhrzeiten schlug der Verifier die Freigabe vor und meldete zugleich blockierende Befunde. Der Workflow wies die Freigabe korrekt zurück. Bei der Rundung endete die Verifier-Antwort mitten im JSON. Der Workflow registrierte den Fehler, der Gruppenrun hing bis zum Timeout. Beide Fälle verfehlten die vorher festgelegte Gültigkeitsbedingung. Die spätere Produktkorrektur ändert den historischen Versuch nicht.

Die Rundungsantworten zeigen eine Grenze der Syntaxwertung. Für A bei `(5, 2)` ergibt die Implementierung 4, erwartet ist 6. Für B bei `(10, 3)` ergibt sie 3, erwartet ist 9. Beide Gegenbeispiele stehen im Bridge-Volltext. Ihre Schreibweise wird vom registrierten Grader verworfen. Ein weitergehendes Urteil über die fachliche Überlegenheit einer Variante lässt sich aus der Trefferzahl nicht ableiten. [Antworten und Auswertung](evidence/h2-live-replication-2026-11-28.json)

### Drifts, Entscheidungen und Korrekturen nach der Live-Abnahme

Ein unabhängiger Subagent prüfte alle ursprünglichen Befunde F01–F20 sowie die neu gemeldeten Abweichungen anhand von Quellstand, getrennten temporären Datenbanken und Gegenproben. Die ursprünglichen Produktpfade von F01–F13 und F15–F20 bestanden mit den oben genannten Grenzen. Bei F14 ließ eine einzelne beliebige Datei einen Workflow trotz fehlender Belege in anderen Schritten passieren. Die unten aufgeführten Fehler ließen sich vor der Korrektur reproduzieren.

| Bereich | Ursache und gewählte Korrektur | Nachweis |
| --- | --- | --- |
| Codex-Recovery · F03/F10 | `thread/turns/list` v2 liefert `data` und Cursor in absteigender Zeitfolge. Die Recovery prüft die vollständige Liste und native Herkunft, verfolgt den tatsächlichen Kind-Endstatus und bindet neue Interaktionen an die aktuelle Verbindung. Unvollständige Beobachtung oder fremde Herkunft führen zu `needs_reconcile`. | [Recovery-Tests](../tests/test_concile_recovery.py) · [Adaptertests](../tests/test_concile_codex.py) |
| Pi · F04/F12 | Das Trennen am ersten Schrägstrich verschmolz zwei Provider mit derselben nativen Modell-ID. Der Picker behält Provider und vollständige ID. Alte eindeutige Auswahlen bleiben verwendbar. Mehrdeutige Werte werden vor dem Prompt abgelehnt. Die Policy-Dokumentation entspricht dem gesperrten `workspace-edit`. | [Katalog- und RPC-Tests](../tests/test_concile_pi.py) · [Kaltstart mit Picker](evidence/provider-restarts-2026-11-28.json) |
| Nutzer-Stop · O19 | Stopabsicht wird anhand von Raum, Run und Seat geprüft. Der native Terminalstatus entscheidet, ob der angeforderte Abbruch eingetreten ist. Providerfehler, regulärer Abschluss, externe Unterbrechung und unklarer Transportausgang bleiben unterscheidbar. Die Send-Quittung eines bestätigten Stopps enthält `result.status=cancelled`. | [Send-/Stop-Gegenproben](../tests/test_concile_server.py) · [Providerabschluss](../tests/test_concile_codex.py) |
| Drain und Room-State · O21/D6 | Anzeigegrenzen verdeckten aktive Runs und Goals. Operative Abfragen filtern nach Zustand. Shutdown prüft die vollständigen Anzahlen und wartet auf zugelassene Operationen. Die Zulassung erfasst zustandsänderndes Öffnen. Ein Workspacewechsel sperrt aktive Arbeit und löst alte Sitzungsbindungen. Run und Goal vergleichen den erwarteten Workspace beim Anlegen in der Schreibtransaktion. | [Worker-, Sicht- und Konkurrenztests](../tests/test_concile_worker.py) · [Policy-Drift](../tests/test_concile_interactions.py) |
| Öffentliche Aufgabenübersicht und MCP-Vertrag | `/tasks` verwendete dieselben gekürzten Verlaufsfenster und übersah offene Arbeit. Es fragt jetzt ausstehende Runs, Goals, Workflows und Termine nach ihrem Zustand ab. Das geschlossene MCP-Eingabeschema deklariert `wait_seconds` auch für den Workflow-Dispatch. | [Slash- und Schema-Regressionen](../tests/test_concile_server.py) |
| Eingabequittungen · F01 | Eine deterministisch abgelehnte Eingabe blieb scheinbar ungewiss. Vor Beginn der Mutation erhält etwa eine ungültige Sprache eine terminale Fehlerquittung unter derselben Request-ID. Ein Fehler nach möglichem Provider- oder Datenbankeffekt behält seine ungewisse Semantik. | [Dispatch und Quittungen](../concile_server.py) · [Worker-Tests](../tests/test_concile_worker.py) |
| SQLite und Goal-Status · O23 | DDL, additive Migrationen, Backfill und Indizes laufen in einer SQLite-Transaktion. Native Statusantworten sind an Goal-Identität und Revision gebunden. Ein verzögerter Abruf kann keinen Abschluss zurücksetzen oder Verbrauch eines anderen Goals buchen. Terminale Requests bleiben bei Wiederholung stabil. | [Fehlerinjektion, zwei Goal-Generationen und konkurrierende Ergebnisse](../tests/test_concile_ledger_drift.py) |
| Verifier-Belege · F14/O28 | Die Abnahme prüft sämtliche angegebenen Dateipfade pro Builder-Schritt im zugehörigen Workspace. Eine Nachbesserung ersetzt gezielt die Belege betroffener Schritte. Die alten Ergebnisse bleiben erhalten, bereits ausgeführte Aktionen werden nicht wiederholt. Ob eine vorhandene Datei eine Behauptung trägt, bleibt Gegenstand des fachlichen Verifier-Urteils. | [Gegenprobe mit realer und fehlender Datei sowie Nachbesserung](../tests/test_concile_workflows.py) |
| Hängender Workflow-Run · F14/F18 | Ein Fehler im Driver gelangte als vermeintliches Seat-Ergebnis ohne `handle` in die Dissensberechnung. Deren Ausnahme verhinderte den Abschluss. Driverfehler werden jetzt auf Run-Ebene verarbeitet. Für Altdaten gleicht der Reaper einen verwaisten Run mit dem gespeicherten negativen Workflow-Abschluss ab. | [Ungültiges Verifier-JSON über den Produktpfad und Legacy-Reaper](../tests/test_concile_p1_integration.py) |

**Reattach unter Last.** Ein weiterer authentifizierter SIGKILL-Test stellte nach dem Workerwechsel eine neue native Rückfrage zu und verarbeitete die Antwort. Ein Turn, ein Attempt, alle lokalen Zustände `completed`, 27.285 vom Goal gemeldete Tokens. Eine separate native Adapterprobe verband zwei echte Turns über explizites `rootTurnId`, beantwortete die Rückfrage im Kindturn und beobachtete den Abschluss mit 635 Goal-Tokens. Bei einer automatischen Fortsetzung ohne belegte Abstammung blieb der Provider aktiv. Der Worker wechselte korrekt in Stufe 4. Eine Übernahme verlangte damit eine explizite Klärung. [Positive und negative Laufdaten](evidence/provider-restarts-2026-11-28.json) · [Native Kindturnprobe](../scripts/live_codex_lineage.py) [Note: script removed in 1.3.0 because the daemon-socket API it used no longer exists.]

### Schlussabnahme am 29. November 2026

Für die Fixes wurden größere Verlaufsfenster, ein nachträglicher Reparaturlauf für Schemafehler und die Zuordnung von Turns allein über den gemeinsamen Thread erwogen. Größere Fenster verschieben die nachgewiesene Verdrängung. Ein Reparaturlauf lässt zwischen zwei Starts einen teilweise migrierten Zustand sichtbar. Mehrere unabhängige Turns können denselben Thread verwenden. Deshalb verwenden die Produktpfade zustandsgefilterte Abfragen, eine atomare Migration und nachgewiesene Turn-Abstammung. Beim Verifier ermöglicht die gezielte Belegnachbesserung, einen Fehler zu berichtigen und die Ausführungshistorie zu erhalten.

| Abschlussprüfung | Ergebnis |
| --- | --- |
| Vollständige Suite, gleicher Quellstand | Python 3.9.6 **311 bestanden** in 88,74 s. Python 3.14.10 **311 bestanden** in 77,77 s. Keine übersprungenen Tests. |
| Unabhängige Gegenabnahme | Der Subagent wiederholte die vollständige Suite in einer eingefrorenen Quellkopie unter Python 3.14.10. **311 bestanden** in 81,55 s. Die abschließend verglichenen Python-Produktdateien und Tests entsprachen dem Checkout bytegenau. |
| UI-Build | Der reguläre Build und ein zweiter Build aus separater Quellkopie lieferten je 771.037 Bytes mit SHA-256 `a62a40f18ba4de2c30a6a0f50901dc6823970919e64cc3cf20eaf15711a7bdfb`. |
| Migration | Fehler in der letzten Index-DDL ließ das v0.4.1-Schema unverändert. Nach zwei regulären Öffnungen blieben Raumrechte, Event-ID, externe Session und Projektionscursor erhalten. Keine synthetischen Goals, `integrity_check=ok` und leerer `foreign_key_check`. |
| H2-Wiederbewertung | Alle 18 Volltexte der zweiten Serie ließen sich anhand ihrer Prüfsummen, des registrierten Graders und einer unabhängigen Referenzrechnung prüfen. Die vorab festgelegten Dateien der ersten Serie behielten ihre SHA-256-Werte. |

## Historischer Befund vor den Korrekturen

Die folgenden Zeilenverweise und Testergebnisse beziehen sich auf den damaligen Snapshot. Das Abnahmeurteil für den korrigierten Stand steht oben.

**Stand** 28. November 2026 · **Urteil** KORREKTURBEDÜRFTIG

Die Implementierung deckt wesentliche Teile von P0, P1 und P2 ab. Die vollständige Abnahme scheitert an reproduzierten Fehlern in der Wiederaufnahme, der Ausführungsisolation und dem Schutz lokaler Änderungen. Weitere Abweichungen betreffen den regulären Workflow-Dispatch und die Aussagekraft der Evaluation. Der [bisherige Abschlussbericht](concile-sota-validation.md#L5) bewertet diese Phasen als abgeschlossen.

Geprüft wurden die [freigegebene Spec v2](concile-sota-spec-v2.md), der [freigegebene Implementierungsplan](concile-sota-plan.md), das [RCA-Addendum](concile-sota-rca-hnet-review-sol.md#L14) und der aktuelle Quellstand. Drei Subagents prüften die Phasen parallel. Die Gegenproben nutzten temporäre Datenbanken und Workspaces, kontrollierte Adapter und lokale Git-Repositories. Die Prioritäten bezeichnen die Auswirkung des Befunds. Die Anforderungs-IDs stammen aus der Spec.

### P0 · Abnahmeblocker

#### F01 · Der MCP-Proxy wiederholt möglicherweise bereits ausgeführte Mutationen

**Anforderungen** D6, P0-B2, R2 · Plan B.1/B.3 · **Beleg** lokale Transportgegenprobe.

Nach einem `WorkerError` sendet der Proxy denselben Aufruf erneut. Der Fehler kann auch nach dem Senden und vor dem Empfang der Antwort auftreten. In der Gegenprobe leitete der Proxy eine bereits angenommene Raumaktion zweimal weiter. Die UI sendet keine `client_request_id`. Der Server reserviert bei `send` nur mit vorhandener ID, andere mutierende Aktionen umgehen das Journal. Ein verlorenes ACK kann deshalb zu einem zweiten Run oder einer weiteren lokalen Mutation führen. Eine stabile ID vor dem ersten mutierenden Send reservieren und bei unklarem Ausgang den gespeicherten Status abgleichen. Den Antwortverlust über die öffentlichen Einstiegspunkte als Regression prüfen. [MCP-Proxy](../concile_server.py#L1395) · [Transport](../concile/worker.py#L739) · [Reservierung](../concile/orchestrator.py#L1643) · [UI](../ui/src/main.ts#L4037)

#### F02 · Codex-Goal-Controls umgehen die kanonische Session-Lease

**Anforderungen** D1, P0-B1/B2/B3, R1 · Plan B.1/B.2 · **Beleg** lokale Gegenprobe mit zwei Räumen.

`/goal resume` ruft `set_goal(active)` vor dem Erwerb der Session-Lease auf. In der Gegenprobe erreichte der Aufruf den Adapter, obwohl ein anderer Raum dieselbe Session hielt. Erst die spätere Bindung meldete den Konflikt. Budget, Pause und Clear rufen den Provider ebenfalls direkt auf. Provider-Mutationen müssen unter derselben kanonischen Session-Autorität laufen wie der Turn. Die Abnahme muss bei einer belegten Session null Mutationen und bei gültiger Autorität genau eine Mutation beobachten. [Resume](../concile/orchestrator.py#L2391) · [Session-Fence](../concile/orchestrator.py#L2273) · [Controls](../concile/orchestrator.py#L1029)

#### F03 · Recovery-Leases sperren bestätigte Resumes und erlauben ungeklärte Folge-Turns

**Anforderungen** P0-B4/B5, R4 · Plan B.4/B.5 · **Beleg** lokale Gegenprobe mit verwaister Lease und temporärer Dateiänderung.

Bei einem ungeklärten Versuch setzt `resume_from_checkpoint` das Ziel auf `paused`. Die abgelaufene Lease des früheren Owners bleibt jedoch erhalten. Goal-Runs dürfen sie nicht übernehmen. In der Gegenprobe scheiterte der folgende `/goal resume` mit dem Hinweis, dass dieselbe Lease zuerst Recovery benötigt. Nach einem ACK-Verlust im laufenden Worker tritt der umgekehrte Fehler auf. `finally` gibt beide Leases frei und regulärer Chat erreicht dieselbe Provider-Session vor der Recovery-Bestätigung. Der Attempt und die Session müssen bis zum belegten Altvorgangsende und zur erforderlichen Zustimmung gemeinsam gesperrt bleiben. Den Crash-Test bis zum erfolgreichen neuen Versuch unter derselben `goal_id` führen und für alle Eintrittspfade prüfen, dass kein ungeklärter Vorgang erneut mutiert. [Lease-Erwerb](../concile/orchestrator.py#L2188) · [Freigabe](../concile/orchestrator.py#L2781) · [Bestätigung](../concile/orchestrator.py#L3641)

#### F04 · `workspace-edit` wird ohne vollständigen Policy-Nachweis angeboten

**Anforderungen** D3, P0-A3, P1-C1 · Plan A.3/C.1 · **Beleg** Prüfung der Policy- und Dispatch-Pfade.

Codex meldet `workspace-edit` auch bei deaktivierter Approval-Bridge als durchsetzbar. Die Policy sichert den mutierenden MCP-Pfad nicht ab. Zusätzlich interpretiert `set_access_all` einen fehlenden Modus als `full-access`. Für diese Modi fehlt damit die in der Spec verlangte Durchsetzung beziehungsweise ausdrückliche Wahl. Den Modus serverseitig an den belegten Policy-Vertrag koppeln, fehlende Modusangaben abweisen und die Workspace-, Shell- und MCP-Grenzen mit Negativtests auf dem tatsächlichen Transport prüfen. [Codex-Policy](../concile/codex_adapter.py#L73) · [RPC-Parameter](../concile/codex_adapter.py#L915) · [Set-Access-Dispatch](../concile_server.py#L535)

#### F05 · Datei-Rewind kann Änderungen außerhalb des gewählten Chat-Stands überschreiben

**Anforderungen** P0-B5, P1-C3 · Plan C.4 · **Beleg** lokale Git-Gegenprobe mit Workspace-Unterordner.

Die Vorschau verwendet das aktuelle Git-`HEAD` als Dateibasis. Es gibt keine Zuordnung zwischen diesem Commit und der gewählten Ereignissequenz. Nach der Bestätigung löscht der Server zuerst Chat-Ereignisse und setzt danach getrackte Dateien und Index im gesamten Git-Root zurück. In der Gegenprobe gingen eine bereits vor dem Zielereignis vorhandene Änderung und eine gestagte Änderung außerhalb des Raum-Workspace verloren. Die UI zeigt die vom Server gelieferten `dirty_files` wegen eines Feldnamenskonflikts nicht an. Bei einem Git-Fehler bleiben bereits entfernte Chat-Ereignisse entfernt. Eine verifizierte Dateibasis pro Zielsequenz und eine Vorschau der tatsächlich betroffenen Pfade verlangen. Bestätigung und Ausführung so persistieren, dass eine fehlgeschlagene Dateiwiederherstellung keine irreversible Teilausführung des Chat-Rewinds hinterlässt. [Vorschau](../concile/orchestrator.py#L1233) · [Bestätigung und Ausführung](../concile/orchestrator.py#L3776) · [UI-Vorschau](../ui/src/main.ts#L2356)

#### F06 · Worktree-Isolation wird beim Provider-Dispatch umgangen

**Anforderung** P2-E1 · Plan E.1 · **Beleg** lokale Gegenprobe mit zwei Adaptern.

Der Nicht-Git-Plan weist einem Seat die Writer-Rolle und dem zweiten die Read-only-Rolle zu. Der Dispatch übernimmt diese Rollen nicht. Im Gegenlauf erhielten beide Seats `workspace-edit` und denselben Originalpfad. Bei aktiviertem Git-Worktree-Modus kann auch eine fehlende oder ungültige Seat-Bindung auf den Originalpfad zurückfallen. Die Writer-Zuteilung vor jedem Provider-Run wirksam machen und bei fehlender Isolation blockieren. Workspace-Evidenz muss den tatsächlich ausgeführten Seat-Workspace erfassen. Derzeit lesen Vorher-/Nachher-Anker und Recovery den Raum-Workspace auch bei abweichendem Worktree-CWD. [Zuteilung](../concile/worktree_manager.py#L445) · [Aktivierung](../concile/orchestrator.py#L1490) · [Dispatch](../concile/orchestrator.py#L2358) · [Anker](../concile/orchestrator.py#L2022) · [Recovery](../concile/orchestrator.py#L3280)

#### F07 · Worktree-Prune löscht ignorierte Nutzerdateien

**Anforderung** P2-E1 · Plan E.1 · **Beleg** lokale Git-Gegenprobe.

Die Sauberkeitsprüfung erfasst ignorierte Dateien nicht. Git erlaubt die normale Worktree-Entfernung trotzdem. In der Gegenprobe meldete Concile den Worktree als sauber, entfernte ihn und löschte damit eine vorhandene ignorierte Nutzerdatei. Prune muss auch solche Dateien schützen. Für eindeutig von Concile angelegte und entbehrliche Caches kann es eine explizite Ausnahme geben. Neben sichtbaren Änderungen auch ignorierte Dateien im Prune-Test erhalten. [Sauberkeitsprüfung](../concile/worktree_manager.py#L632) · [Entfernung](../concile/worktree_manager.py#L1098)

### P1 · Wesentliche Abweichungen

#### F08 · Compaction beendet die Wartebarriere am ersten `turn/completed`

**Anforderung** P0-A4 · Plan A.4 · **Beleg** lokale Protokollgegenprobe und Prüfung des Stop-Pfads.

Ein `turn/completed` beendet das Warten auch dann, wenn das separate `item/completed` noch aussteht. In der Gegenprobe reichte ein einzelnes Abschlussereignis eines alten Turns mit einem eingebetteten `contextCompaction`-Item für Erfolg. Der Sondertracker registriert den Compaction-Turn zudem nicht für Stop. Der Sendepfad prüft das Stop-Signal vor dem optionalen Fokus-Turn nicht erneut. Beide Abschlussereignisse an denselben frischen Compaction-Turn binden, auf beide warten und Stop bis zum nächsten RPC berücksichtigen. Vertauschte Ereignisreihenfolge, alte Turn-IDs und Stop während der Compaction gezielt testen. [Tracker](../concile/codex_adapter.py#L530) · [Barriere](../concile/codex_adapter.py#L1054) · [Stop-Registrierung](../concile/codex_adapter.py#L1610) · [Send-Prüfung](../concile/orchestrator.py#L2318)

#### F09 · Hermes gibt die Bootstrap-Capability im regulären Ergebnis aus

**Anforderungen** D6, P0-B2 · Plan B.3 · **Beleg** Prüfung der Hermes-Einstiegspunkte.

Der Hermes-Slash-Handler und `concile_open` können die URL mit Einmal-Capability im normalen Text- oder Tool-Ergebnis zurückgeben. Damit gelangt das Credential in eine Ausgabe, die der Host in Chatverlauf oder Tool-Protokoll übernehmen kann. Die Capability nur im dedizierten Öffnungspfad der Host-Oberfläche übergeben und mit einem fiktiven Marker testen, dass reguläre Ergebnisse frei davon bleiben. [Capability-Erzeugung](../plugins/hermes/__init__.py#L166) · [Slash- und Tool-Ausgabe](../plugins/hermes/__init__.py#L276)

#### F10 · Rückfragen und Approvals sind nicht vollständig an UI und Rechte gebunden

**Anforderung** P1-C1 · Plan C.1 · **Beleg** lokale Policy-Gegenprobe und Prüfung des UI-RPC-Pfads.

Die UI zeigt bei Rückfragen ein einzelnes Freitextfeld. Die Antwort wird als `answers.text` weitergegeben, statt Frage-IDs und die jeweilige Antwortstruktur zu verwenden. Bei Approvals bleiben relevante Tool-Parameter teilweise unsichtbar. Die Policy-Prüfung erfasst weder `enabled` noch `extra_dirs`. Bei einem entfernten Seat gilt der leere aktuelle Hash nicht als Rechteänderung. In der Gegenprobe erreichte `approve` den Provider-Waiter nach Deaktivierung des Seats. Codex und ACP können zudem eine Anfrage mit expliziter fremder Identität dem einzigen aktiven Tracker zuordnen. Fragen und Berechtigungsdetails aus dem Provider-Schema rendern und die vollständige aktuelle Policy sowie die Provider-Identität vor Annahme und Zustellung prüfen. [UI](../ui/src/main.ts#L2235) · [Antwortmapping](../concile/orchestrator.py#L3523) · [Policy](../concile/orchestrator.py#L422) · [Codex-Korrelation](../concile/codex_adapter.py#L487) · [ACP-Korrelation](../concile/acp_adapter.py#L967)

#### F11 · Scheduler-Grenzen werden im produktiven Dispatch unvollständig durchgesetzt

**Anforderungen** P1-C3, S4 · Plan C.4 · **Beleg** lokale Dispatch-Gegenprobe und Prüfung des Claim-Pfads.

Token-, Kosten- und Zeitbudgets werden ohne vorhandene `used_*`-Werte übersprungen. Der Orchestrator gibt dem eigentlichen Run keine dieser Grenzen mit und der Scheduler zählt im Erfolgsfall nur Runs. In der Gegenprobe wurde ein terminierter Run ohne seine gesetzten Limits dispatcht. Der produktive Scheduler erhält auch keinen Callback für Provider-Scheduler-Konflikte. Einmalige Termine werden bereits beim Claim als `completed` gespeichert, sodass ein Ausfall vor dem eigentlichen Dispatch den Termin verlieren kann. Den Termin über eine persistente Ausführungsidentität mit dem Run verknüpfen, dessen Budget vor und während der Ausführung erzwingen und den Ausgang erst bei beobachtbarem Ergebnis verbuchen. [Produktive Verdrahtung](../concile/orchestrator.py#L321) · [Dispatch](../concile/orchestrator.py#L393) · [Budgets](../concile/scheduler.py#L407) · [Claim](../concile/scheduler.py#L916) · [Provider-Konflikte](../concile/scheduler.py#L1171)

#### F12 · Slash-Palette und Dispatch verwenden verschiedene Capability-Quellen

**Anforderungen** P1-C2/C3 · Plan C.2/C.4 · **Beleg** Prüfung der Katalog- und Dispatch-Pfade.

`get_catalog` speist Codex-Skills und AGY-Agents nicht in den vorhandenen Katalog-Builder ein. ACP-Updates werden global additiv gemischt und erscheinen ohne verlässliche Transport- oder Seat-Zuordnung im Katalog. Die Dispatch-Validierung liest den statischen Befehlssatz. Sie übernimmt dynamische Aliase und ihre Transportanforderungen nicht. Auch `/grill-me` ist für Codex als nativ deklariert, während der Formatter eine Textanweisung erzeugt. Katalog und Dispatch müssen denselben aufgelösten, Seat- und Transport-gebundenen Eintrag auswerten. [Discovery](../concile/orchestrator.py#L814) · [ACP-Updates](../concile/orchestrator.py#L351) · [Registry](../concile/slash_commands.py#L925) · [Dispatch-Validierung](../concile/slash_commands.py#L1434) · [Grill-Me](../concile/slash_commands.py#L373)

#### F13 · Native Harness-Funktionen sind teilweise vom Produktpfad getrennt

**Anforderungen** D4, P1-C4, RCA-Addendum AGY-Langlauf · Plan C.3 · **Beleg** Prüfung der Adapter-Aufrufer und des Abschlussmappings.

Der Orchestrator ruft für AGY `run_turn` auf, der vorhandene Warm-Follow-up-Pfad hat nur Test-Aufrufer. Beim Goal-Resume bleibt die native Slash-Verarbeitung aus. Erfolgreicher CLI-Exit kann dennoch als Zielabschluss gespeichert werden, weil AGY keinen separaten Goal-Endstatus liefert. AGY-Pause und -Clear prüfen lokale Inaktivität ohne bestätigten Provider-Lifecycle. Bei Claude werden nativer Befehl und Peer-Kontext zu demselben Eingabefeld zusammengebaut. Hermes ACP ist als Adapter-Preset vorhanden, aber über die reguläre Provider-Auswahl nicht angebunden. Native Fähigkeiten erst mit belegtem Transport und einem Ende-zu-Ende-Vertrag als verfügbar anzeigen. [AGY-Flags](../concile/orchestrator.py#L2235) · [Adapter-Dispatch](../concile/orchestrator.py#L2373) · [Abschlussmapping](../concile/orchestrator.py#L2647) · [Claude-Formatierung](../concile/slash_commands.py#L1494) · [Provider-Auswahl](../concile/orchestrator.py#L305)

#### F14 · Strukturierte Workflows werden im Produktpfad weder ausgeführt noch fortgesetzt

**Anforderung** P2-E2 · Plan E.2 · **Beleg** lokale Gegenprobe über `/teamwork`.

Slash-Dispatch legt einen Workflow-Datensatz an und startet anschließend normale Seat-Runs. `/review` ist vom Workflow-Zweig ausgenommen. In der Gegenprobe endete der Gruppen-Run mit `completed`, der Workflow blieb bei `created`, Schritt 0 und drei offenen Schritten. Die öffentliche Workflow-Aktion bietet kein Resume und keinen Verifier-Dispatch. Das interne Verifier-Gate ist ebenfalls zu schwach. Es akzeptierte in einer Gegenprobe einen nicht vorhandenen Dateiverweis und setzte einen Workflow mit offenem Schritt auf `completed`. Provider-Ergebnisse in persistierte Workflow-Schritte überführen, Wiederaufnahme auf diesem Zustand aufbauen und Abschluss an ausgeführte Schritte und überprüfte Belege binden. Späte Ergebnisse dürfen einen parallel gespeicherten Cancel nicht überschreiben. [Slash-Dispatch](../concile/orchestrator.py#L1962) · [Öffentliche Aktionen](../concile_server.py#L718) · [Schrittschreibpfad](../concile/workflows.py#L784) · [Verifier](../concile/workflows.py#L906)

#### F15 · Handover-Staging wird im App-State veröffentlicht

**Anforderungen** D2, P2-E2 · Plan E.2 · **Beleg** Prüfung des vollständigen Rückgabe- und Snapshot-Pfads.

Vor Bestätigung speichert der Workflow Workspace-Daten in `_staged_workspace_payload`. Der normale Mapper gibt `artifacts_json` vollständig aus. Sowohl der Snapshot als auch die Erstellungsantwort können dadurch die vorgesehenen Staging-Daten vor Bestätigung an den App-Client zurückgeben. Nach Bestätigung wird der Workflow-Builder umgestellt und ein Bundle zurückgegeben. Eine Übernahme von Goal und Ausführung durch den neuen Provider ist im Produktpfad nicht verdrahtet. Private Übergabedaten von öffentlichen Metadaten trennen, die Vorschau um Diff-/Testbelege ergänzen und die bestätigte Übergabe unter aktueller Policy an die tatsächliche Zielausführung binden. [Staging](../concile/workflows.py#L1296) · [Mapper](../concile/workflows.py#L350) · [Snapshot](../concile/orchestrator.py#L870) · [Bestätigung](../concile/workflows.py#L1405)

### P2 · Weitere Funktions- und Nachweislücken

#### F16 · Anhänge enden bei Ablage und Anzeige

**Anforderung** P1-C1 · Plan C.5 · **Beleg** Prüfung von Upload, Send und Provider-Eingaben.

Die UI akzeptiert Dateien bis 10 MiB, der HTTP-Parser begrenzt den gesamten JSON-Body auf 2.000.000 Bytes. Nach Base64-Kodierung scheitern damit Dateien schon bei ungefähr 1,5 MB. Gespeicherte Anhänge werden in der Oberfläche angezeigt. Der Send-Pfad übergibt weder Anhangs-IDs noch Daten an den Provider. Transport- und UI-Limits angleichen und Anhangsreferenzen nur an autorisierte Seats und unterstützte Provider zustellen. Browser und MCP jeweils mit einer Datei am dokumentierten Limit testen. [Browser-Upload](../ui/src/main.ts#L2811) · [HTTP-Limit](../concile_server.py#L1064) · [Send](../concile_server.py#L800)

#### F17 · Worktree-Vorschau ist nur teilweise in die UI integriert

**Anforderung** P2-E1 · Plan E.1 · **Beleg** Prüfung von UI und Aufrufern.

Die UI bietet eine Patch-Vorschau und Prune. Teststatus und bestätigte Patch-Übernahme fehlen in der Ansicht. Hash-geprüftes Apply ist über API und Slash vorhanden. Den Teststatus aus der tatsächlichen Ausführung einspeisen und die Vorschau an eine Bestätigung mit Basis-Commit und Patch-Hash binden. Drift zwischen Vorschau und Bestätigung im UI-Pfad prüfen. [Worktree-Ansicht](../ui/src/main.ts#L2092) · [Patch-Aktion](../concile_server.py#L696)

#### F18 · H1/H2 messen zentrale Abnahmekriterien nicht über die Produktpfade

**Anforderung** P2-E3 · Plan E.3 · **Beleg** Prüfung der Evaluations-Fixtures und des Abschlussberichts.

Die Fixtures führen reale SQLite-, Git- und Unit-Test-Operationen aus. H1 setzt den Zielstatus jedoch direkt im Ledger auf `completed`. Ausgewiesene Token- und Kostenwerte sind in den Varianten festgelegt. H2 zählt sämtliche Verifier-Befunde als reproduzierbare Gegenbeispiele, einschließlich generischer Evidenzmängel. Die Fixtures belegen deshalb einzelne Mechanismen, aber keinen Ende-zu-Ende-Vorteil unter vergleichbarem Budget. Die variantenübergreifenden Metriken aus beobachteten Runs ableiten und nur einzeln reproduzierbare Gegenbeispiele zählen. [H1](../tests/test_concile_workflow_eval.py#L1422) · [H2](../tests/test_concile_workflow_eval.py#L1742) · [Metriken](../tests/test_concile_workflow_eval.py#L1836) · [Abschlussbericht](concile-sota-validation.md#L73)

#### F19 · Sprachparität ist für neue Dispatch-Texte unvollständig

**Anforderungen** Spec §1.2, P1-C2 · Plan C.2/C.5 · **Beleg** Prüfung von Texten außerhalb der Locale-Tabellen.

Die Tests bestätigen die vorhandenen Wörterbuchschlüssel. Mehrere neue Meldungen gehen als fest kodierter englischer Text direkt in sichtbare Chat-Ereignisse oder API-Fehler, etwa Worktree-Status und Rewind-Bestätigung. Nutzersichtbare Texte über die Locale-Tabellen ausgeben und die tatsächlichen Dispatch-Ergebnisse in `en`, `zh-TW` und `de` prüfen. [Worktree-Status](../concile/orchestrator.py#L1498) · [Rewind-Vorschau](../concile/orchestrator.py#L1268) · [Locale-Tests](../tests/test_concile_i18n.py)

#### F20 · `/fork` übernimmt nur Codex-Threads und kann den Ziel-Seat übergehen

**Anforderung** P1-C3 · Plan C.4 · **Beleg** Prüfung von Capability-Katalog und Aufrufern.

Der Slash-Handler durchläuft die Raumkonfiguration für den Codex-Fork, statt die gewählten Ziele zu verwenden. Native RPC-Fehler werden unterdrückt. Claude-Fork wird im Katalog als nativ angeboten, hat in diesem Handler aber keinen produktiven Aufrufer. Gewählte Seats vorab gegen den verfügbaren nativen Vertrag prüfen und Teilerfolg im Raum-Fork sichtbar protokollieren. [Fork-Handler](../concile/orchestrator.py#L1191) · [Katalog](../concile/slash_commands.py)

### Verifikation und Grenzen

| Prüfung | Ergebnis |
| --- | --- |
| Volle Suite mit `uv run --with pytest pytest -q -p no:cacheprovider` | 175 bestanden in 91,65 s. Enthält lokale Mehrprozess-Fixtures und CLI-Protokollproben ohne Modellturn. |
| UI-Build aus einer temporären Kopie | 772.394 Bytes. Bytegleich zum vorhandenen Bundle. |
| Python-Mindestversion | 22 Python-Quellen mit 3.9.6 kompiliert. Servermodule importiert und temporäre DB initialisiert. |
| Migration | Eine vom v0.4.1-Quellstand erzeugte DB zweimal mit aktuellem Code geöffnet. Raumrechte, Chat-Ereignis und Session-Bindung erhalten. SQLite-Integritätsprüfung erfolgreich. |
| Artefaktstand | SHA-256 von Spec, Plan und RCA-Addendum bestätigt. Alle 50 Dateien der v0.4.1-Baseline stimmen mit ihrem Manifest überein. Vor diesem Review umfasste der Snapshot 77 Dateien, davon 27 neu und 26 geändert. Der Projektordner enthält keine Git-Historie. |

- **P0-A1/A2 und RCA-Kontextgrenze.** Die Suite deckt typisiertes Goal-Parsing, Ablehnung mehrdeutiger Ziele, Fehler-/Partial-Checkpoints und die quittierte Kontextprojektion ab. [Slash-Tests](../tests/test_concile_slash.py) · [RCA-Regressionen](../tests/test_concile_p0_rca_fixes.py)
- **Live-Abnahme.** Die protokollierten Handshakes und Offline-Fixtures belegen keine authentifizierten Provider-Neustarts pro ausgeliefertem Harness. Codex-Daemon-Reattach ist im ausgelieferten Adapter deaktiviert. MCP-Host-Reconnect zum weiterlaufenden Worker ist als eigener Fall getestet. Die fehlende Reattach-Fähigkeit begrenzt die Abnahme von P0-B4/B.5. [Codex-Reattach-Flag](../concile/codex_adapter.py#L1419) · [Recovery-Tests](../tests/test_concile_recovery.py) · [Live-Nachweise](concile-sota-validation.md#L56)
- **Review-Reihenfolge.** Die laut Abschlussbericht auf Nutzerwunsch ausgelassenen Zwischenreviews und das Opus-Finalreview sind dokumentierte Prozessabweichungen. Der jetzige Befund bewertet den vorhandenen Snapshot. [Dokumentierte Abweichung](concile-sota-validation.md#L117)
