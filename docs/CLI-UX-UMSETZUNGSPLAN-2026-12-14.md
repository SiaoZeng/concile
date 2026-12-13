# Concile · Plan für verlässliche Übergaben

Stand 14. Dezember 2026 · Ausgangspunkt `96169c6` auf `codex/autopilot-peer-delivery` nach `c6565cc`. Die Kennungen entsprechen der CLI- und UX-Analyse vom 14. Dezember. Dieser Plan beschreibt den lokalen Entwicklungsstand. Eine Betriebsfreigabe steht aus.

**Empfehlung.** Vor einem breiteren Einsatz zuerst Zugriffsgrenzen und native Aktionen von Antigravity prüfen. Danach den Zielabschluss vom Eingang einer Antwort trennen und fehlende Kontextteile nachvollziehbar machen. Die Benutzeroberfläche soll an jeder Stelle nur den jeweils belegten Zustand zeigen.

## Welche Entscheidung braucht der Nutzer?

| W-Frage | Antwort und beobachtbares Kriterium |
|---|---|
| Wer darf was? | Der Nutzer wählt den Seat und dessen Zugriff. Ein Providerwechsel darf keine weitergehende Berechtigung speichern. |
| Wer antwortet? | Die Vorschau nennt genau die Seats, die der Server für diese Eingabe als Antwortende plant. Andere Seats können später Raumhistorie erhalten. |
| Wann gilt eine Anweisung? | Eine Anweisung mit Run-ID gilt genau bis zum Ende dieses Runs. Ein bestätigter Versand lässt die Antwort weiterhin offen. |
| Was kam an? | Pro Seat sind ausgewählte, übermittelte und ausgelassene Abschnitte unterscheidbar. Eine gelesene Nachricht oder eine bestimmte Modellentscheidung lässt sich daraus nicht ableiten. |
| Woran erkennt man Abschluss? | Eine Antwort, ein abgeschlossenes Ziel und eine erfolgreiche native Aktion brauchen jeweils ihren eigenen Nachweis. |
| Warum blieb die Sitzung stehen? | Der koordinierende Prozess wartete auf einen laufenden Seat. Zwischen Warteereignis und manuellem Stopp lagen rund 9 h 42 min. Warum der Turn selbst so lange offenblieb, ist ungeklärt. |
| Woher wissen wir das? | Historische Sequenzen 1203–1219 belegen den Ablauf. Browser mit isolierter SQLite-Datenbank, gesteuerte Turnwechsel und Protokoll-Replays prüfen die Mechanismen. Der tatsächliche Kenntnisstand eines Modells bleibt offen. |

### Ursachen und Gegenproben

1. **Rechte und Empfänger.** Die UI ersetzte einen gesperrten Modus durch einen verfügbaren und wertete Erwähnungen unabhängig von der Befehlsart aus. Der Server übernahm den Modus und wählte für die Diskussion die ganze Gruppe. Die Gegenprobe mit normalem Chat adressierte nur einen Seat.
2. **Steuerung.** Der allgemeine Treiber adressiert Seat und Sitzung. Beide können einen Turnwechsel überdauern. Ein veralteter Auftrag erreichte im Replay den neuen Turn, obwohl die Quittung den alten Run nannte. Der separate Codex-Pfad prüft zusätzlich native Kennungen.
3. **Abschluss.** Die Codex-Auswertung bevorzugte vorhandene Deltas und übersah das Review-Urteil. Bei Claude reichte ein erfolgreiches Prozessende. Ein alter Status konnte durch Abschneiden der letzten Meldung wieder maßgeblich werden. Die Gegenprobe enthält zwei widersprechende Marker und prüft die tatsächliche Entscheidung des Autopiloten.
4. **Kontext.** Der Absender kürzt seine Antwort vor dem Speichern. Der Empfänger kürzt beim Zusammenstellen des Prompts erneut. In der zweiten Stufe wird schon für einen kurzen Ausschnitt die Sequenz vorgemerkt. Eine native Sitzung kann Details behalten. Das erklärt, weshalb ein kleinerer Prompt allein noch keinen Gedächtnisverlust nachweist.
5. **Warten.** Die 42 Marker im abgebrochenen Turn meldeten alle `continue`. Ihr sofortiges Ausführen hätte den Turn nicht beendet. Ein aktives Tool kann die Ruheüberwachung aussetzen. Unabhängig davon hat der Koordinator seit `96169c6` eine einmalige Eskalation nach standardmäßig 900 Sekunden je Ziel-Run. Sie erzwingt kein Ende des Provider-Turns.

## Lösungsraum

Naheliegend sind ein größerer Prompt, der jeweils neueste Verlauf oder eine kürzere Frist. Alternativ kann Concile vor jeder Wirkung die Bindung prüfen, den Plan direkt vom Server beziehen oder den Verlauf als abrufbare Abschnitte behandeln.

| Option | Gewinn | Kosten und Risiko | Kritische Annahme | Kleinster entscheidender Test |
|---|---|---|---|---|
| A · Status quo mit zusätzlichen Hinweisen | Schnelle Orientierung ohne geänderte Abläufe | Fehlzustellungen bleiben möglich | Der Nutzer erkennt jede Abweichung rechtzeitig | Alte Anweisung nach Runwechsel senden und native Aufrufe zählen |
| B · Lokale Vorschau mit serverseitigen Schranken und gemeinsamen Testfällen | Unmittelbare Rückmeldung ohne zusätzliche Anfrage, gezielte Fehler bleiben isoliert | Zwei Parser können auseinanderlaufen | Die gemeinsame Fallmenge erfasst relevantes Verhalten | Dieselben Texte durch Chromium und `route_send` schicken |
| C · Server erstellt einen kurzlebigen Sendeplan | Ein Ort für Empfänger, Rechte und native Fähigkeiten | Zusätzliche Latenz und veraltende Vorschauen | Benutzer können einen geänderten Plan vor dem Senden prüfen | Zwischen Vorschau und Senden einen Seat deaktivieren. Entwurf bleibt erhalten, kein zusätzlicher Empfänger |
| D · Kontext in abrufbaren Abschnitten mit Empfangsnachweis | Lücken bleiben sichtbar und sind gezielt nachlieferbar | Schema, Speicher und Rückwärtskompatibilität | Der Zusatzaufwand verhindert nachweisbar Verlust oder Duplikate | Ein gekürztes Ereignis über zwei Turns vollständig abdecken und danach exakt null Wiederholungen zählen |

**Entscheidung als Vorschlag.** B für die unmittelbaren Brüche, D in zwei Stufen für den Kontext. C erst dann, wenn weitere Parserabweichungen oder Änderungen während des Sendens relevante Empfängerwechsel zeigen. A allein scheitert am reproduzierten Runwechsel. Reines Umsortieren kann alte offene Aufgaben dauerhaft verdrängen. Ein pauschaler Abbruch kann laufende Schreibvorgänge mit unklarem Ausgang hinterlassen. Eigene Zwischenstände generell zu verwerfen würde bei verlorener Sitzung die einzige erhaltene Quelle entfernen.

## Sollablauf

```mermaid
flowchart TD
  A[Seat und Zugriffsmodus wählen] --> B{Modus durchsetzbar?}
  B -->|Nein oder unklar| C[Gesperrt anzeigen und Änderung getrennt anbieten]
  C --> A
  B -->|Ja| D[Empfänger und Wirkung vor Senden anzeigen]
  D --> E{Ziel des Auftrags}
  E -->|Wartender Run| F[Notiz für diesen Start vormerken]
  E -->|Laufender Run| G{Identität aktuell?}
  G -->|Nein| H[Entwurf retten und Ziel erneut prüfen]
  G -->|Ja| I[Steering quittieren und Antwort offen halten]
  E -->|Neuer Run| J[Kontext und offene Abschnitte bestimmen]
  F --> J
  J --> K[Provider ausführen und Empfang getrennt erfassen]
  I --> L[Zeit, Tool, Freigabe und offene Bitte zeigen]
  K --> L
  L --> M{Endergebnis bestätigt?}
  M -->|Nein| N[Zwischenstand erhalten und Klärung anbieten]
  M -->|Ja| O[Antwort, Ziel, Verbrauch und Kontext getrennt bewerten]
  O --> P{Entscheidung erforderlich?}
  P -->|Ja| N
  P -->|Nein| Q[Abschluss oder geplante Folgerunde]
```

### Vorschläge für sichtbare Zustände

Diese Texte zeigen die beabsichtigte Bedienung. Zahlen und Namen sind Beispiele. Die Anzeige benötigt jeweils das aufgeführte Signal.

| Ort | Beispiel | Voraussetzung | Mögliche Aktion |
|---|---|---|---|
| Providerkarte | „Codex gewählt · Lesezugriff gesperrt“ | Gespeicherter Modus und wirksame Richtlinie | Anderen Provider wählen oder Zugriffsmodus bewusst ändern |
| Composer | „Diskussion · @alpha und @beta antworten“ | Aufgelöste Liste aktiver Empfänger | Auf gezielten Chat wechseln |
| Live-Karte | „@beta hat die Anfrage erhalten · Antwort offen“ | Native Empfangsbestätigung zum selben Run | Anfrage öffnen oder betroffenen Turn stoppen |
| Live-Karte | „Zustellung unbestätigt · Prüfung in 7 Minuten“ | Offene Bitte mit gültiger Frist | Entwurf ansehen und auf den nächsten Turn warten |
| Kontextdetails | „12 Beiträge · 1 Auszug · 1 ältere Bitte offen“ | Quellen und übertragene Bereiche je Sitzung | Fehlenden Abschnitt laden |
| Zielkarte | „Antwort gespeichert · Zielstatus offen“ | Antwort vorhanden, terminaler Zielbeleg fehlt | Ergebnis prüfen und Ziel bestätigen oder fortsetzen |

**Grenze für automatische Aktionen.** Ist lediglich ein lokaler Ausgabeversuch bekannt, darf die Live-Karte keinen Empfang versprechen. Nach dem Stop bleibt eine ungeklärte externe Wirkung sichtbar. Bei einem Sitzungswechsel wird vor jeder Wiederholung das neue Ziel angezeigt.

## Was auf dem Branch umgesetzt ist

Die Änderungen sind lokal getrennt. `b4868f3` enthält Rechte, Routing und das gebaute UI, `8587cfe` die an einen Run gebundene Steuerung und `b54b023` die Verarbeitung der Antworten. Für einen Teil-Rollback den betroffenen Commit isoliert prüfen. Bei Abhängigkeiten die jüngste Änderung zuerst zurücknehmen und die Schutzgrenze weiterhin durch eine Sperre sichern.

| Bereich | Geänderte Regel und Test | Geltungsgrenze |
|---|---|---|
| U1 / C4 | [Providerkarte](../ui/src/provider_panel.ts) erhält den Modus. [Speichern](../concile/event_log_rooms.py) verhindert bei `update_seats` die gleichzeitige Erweiterung beim Provider-, Instanz- oder Handlewechsel. [Server-Test](../tests/test_concile_server.py) prüft auch den getrennten zweiten Schritt. | Neue Räume behalten ihren Standard. Alte gespeicherte Rechte werden nicht umgeschrieben. Bei mehreren verschwundenen Handles gilt für Ersatz im selben Schreibvorgang die engste mögliche Grenze. |
| U2 | [Vorschau und Befehlsprüfung](../ui/src/utils.ts) verwenden dieselbe Regel für `/discuss`, `/goal` und `/btw`. [Chromium](../tests/test_concile_ui_e2e.py) vergleicht acht Eingaben mit dem Python-Planer und prüft die sichtbare Sperre beim Providerwechsel. | Explizite API-Ziele bleiben ein eigener Aufrufpfad. |
| U3 | [RunRegistry](../concile/services/runtime.py) prüft den ursprünglichen Run unter derselben Sperre wie die Freigabe des Seats. [Replay](../tests/test_concile_characterization.py) prüft null Aufrufe und keine Erfolgsnotiz für eine alte ID sowie einen gültigen Folgeauftrag. | Gilt für Aufträge mit Run-ID. Eine manuelle Eingabe ohne ID adressiert weiterhin die gerade aktive Sitzung. |
| C1 / C2 | [Codex](../concile/codex_adapter.py) berücksichtigt Endelemente, trennt fremde Turn-IDs und behält abgeschlossene Elternbeiträge bei Ziel-Folgeturns. Ein natives Review benötigt ein widerspruchsfreies Urteil. [Replays](../tests/test_concile_codex.py) und [Kontexttest](../tests/test_concile_p0_rca_fixes.py) prüfen beide Pfade. | Ein reiner Deltastream bleibt bei gewöhnlichen Antworten möglich. Natives Review ohne Urteil verlangt Klärung. |
| CL-2 / CL-4 | [Claude](../concile/claude_adapter.py) behandelt Exit 0 mit null oder mehreren Ergebnisdatensätzen als ungeklärt. [Test](../tests/test_concile_claude.py) erhält den Teilstand. | Das ist ein Schutz gegen mehrdeutige Antworten. Die Auswertung mehrerer eigenständiger Ergebnisse in einem Prozess steht aus. |
| C3 | [Antwortbegrenzung](../concile/reply_text.py) liest bei langen Antworten die Steuerfelder aus dem redigierten Gesamttext, behält Anfang und Ende und reicht die Felder bis zur Entscheidung durch. [Replay](../tests/test_concile_characterization.py) verbirgt den entscheidenden Marker vollständig in der ausgelassenen Mitte. | Gilt für die geänderten Codex-, Claude- und Antigravity-Pfade. Ausgelassener Freitext ist nach dem Speichern nicht automatisch wiederherstellbar. Die nächste Promptprojektion ist ein eigener Arbeitsschritt. |

### Wiederholung der ursprünglichen Gegenproben

Die lokalen Audit-Proben vom 14. Dezember wurden auf `b54b023` nochmals mit temporären Datenbanken ausgeführt. Die erwartete Ausnahme bei der alten Run-ID wurde im Testaufruf abgefangen. Die ursprünglichen Proben blieben unverändert.

| Probe | Beobachtung | Urteil |
|---|---|---|
| Providerwahl im Browser | Codex und Antigravity standen danach beide auf `read-only`. | U1 im geprüften Fall behoben |
| Zwei Diskussionen und ein einzelner Chat | Vorschau und effektive Aufrufe ergeben dreimal @alpha und zweimal @beta. | U2 im geprüften Fall behoben |
| Alte Run-ID mit wiederverwendeter ACP-Sitzung | Der Server wies den Auftrag als veraltet zurück. | U3 im geprüften Fall behoben |
| Elf ältere Beiträge, Warnung und eigener Zwischenstand | Warnung im ersten Prompt, ältere Beiträge später vollständig. Eigener Zwischenstand wurde ohne Schluss quittiert und nicht erneut angeboten. | Priorisierung wirksam, K1 offen |
| 48 spätere Peer-Beiträge oder 48 interne Hinweise | Direkte Bitte wird im ersten Fall verdrängt. Im zweiten Fall erschien eine reguläre Nachricht erst nach einer leeren Quittung. | K2 offen |
| 251 bestätigte Ereignisse oberhalb einer Lücke | 250 Bestätigungen gespeichert, der erste bereits bestätigte Text erschien erneut. | K2 offen |

## Umsetzung und Prüfstand

PR #23 hat die erste Stufe integriert. Die folgenden Arbeitspakete bauen auf dem Merge `eea0e5d` auf. Die Matrix oben dokumentiert den damaligen Stand vor der zweiten Stufe. Ein Haken bezeichnet eine implementierte Änderung mit gezieltem Test. Die Betriebsfreigabe ist getrennt.

| Bereich | Ergebnis | Reproduzierbare Prüfung |
|---|---|---|
| Antigravity | Nur Stream-JSON mit Sandbox und gesperrten Werkzeugen für Lesezugriff. Die strengere Route kann keine native Kompaktierung oder Live-Steuerung anbieten. Nebenfragen verwenden eine isolierte Sitzung. | `test_compact_integration.py`, `test_concile_agy_acp_and_fast_btw.py`. Ein simulierter Prozess prüft lokale Vorabfreigaben und Sperren. Der echte CLI-Start ohne Prompt prüft den Aufruf. Eine tatsächliche Modellaktion in der Sandbox bleibt ungetestet. |
| Ziele und Kosten | Eine reguläre Textantwort ist ein Beitrag. Nur eine nachweisliche Zielentscheidung oder eine Bestätigung der aktuellen Revision schließt das Ziel. Ein unklarer Sitzungszähler blockiert die Fortsetzung mit Geldbudget bis zu einem explizit neuen Budget. | `test_cli_evidence.py`, `test_concile_claude_delivery.py`, `test_concile_codex_delivery.py`. Die Zuordnung des kumulativen Claude-Zählers basiert auf dem Feld und der Sitzungs-ID. Mehrere Ergebnisse ohne eindeutige Zuordnung verlangen Klärung. |
| Kontext | Migration 008 ergänzt die offenen Zeichenbereiche je Sitzung. Vollständige Quittungen bleiben oberhalb einer Lücke erhalten. Die Nachlieferung belegt den nächsten regulären Chatplatz im Rahmen des Budgets. | `test_context_coverage.py` prüft Datenbankkopie, Wiederöffnung, Wiederholung, Rewind, Fork, Import und die große Zwischenantwort. Früher vollständig quittierte Auszüge lassen sich rückwirkend nicht rekonstruieren. |
| Laufende Turns | Die Wartekarte zeigt Run, Empfänger, Frist und Fortschritt. Statuszeilen im laufenden Text erzeugen maximal einen Hinweis. Die Zeit der letzten Änderung bleibt im Arbeitsspeicher. | `test_autopilot_peer_delivery.py`, `test_concile_ui_e2e.py`, `test_concile_bench.py`. Keine zusätzliche Datenbanktransaktion pro Textfragment. |
| Versionen | Codex 0.171.0 und 0.177.3 haben getrennte Vertragsbeispiele. Der generierte Vertrag entspricht 0.177.3. | `python3 -B scripts/gen_codex_protocol.py --check` mit der passenden CLI und die beiden Dateien in `tests/fixtures/codex-*.json`. |

**Rücknahme bei Datenbankversion 8.** Vor dem ersten Einsatz eine konsistente SQLite-Sicherung anlegen und die Wiederherstellung an einer Kopie testen. Ein älterer Worker verweigert das neue Schema. Für einen Rückbau nach neuen Schreibvorgängen einen kompatiblen Leser verwenden und offene Bereiche erhalten. Eine ältere Sicherung nur nach Abgleich der seitdem hinzugekommenen Daten zurückspielen. Keinen Schemawert von Hand zurücksetzen.

## Arbeitspakete in Ausführungsreihenfolge

Die Prioritäten sind eine technische Empfehlung. P1 bezeichnet eine falsch bestätigte Wirkung oder eine ungeklärte Schutzgrenze. P2 bezeichnet eine verzögerte, missverständliche oder unvollständige Rückmeldung. Kostenfehler sind P1, sobald eine automatische Entscheidung davon abhängt. Pfade in der folgenden Liste beziehen sich auf den Repository-Stamm.

### 1 · P1 · Antigravity und native Operationen

- [x] **AG3 · Schutzgrenze prüfen.** In `concile/agy_adapter.py`, `concile/providers/acp/adapter.py` und `concile/providers/oneshot_drivers.py` die effektive Richtlinie je Transport ermitteln. In einem isolierten Testprojekt eine harmlose Schreibanforderung mit ablehnender und bereits erlaubender lokaler Regel prüfen. Die Testdatei muss unverändert bleiben, der Lesetest funktionieren. Ohne tragfähigen Nachweis den betroffenen Modus in Katalog und Ausführung sperren. Rücknahme über Abschalten des unbestätigten Pfads. Der bisherige Befund belegt eine abweichende Konfiguration, keinen erfolgreichen Schreibzugriff.
- [x] **AG2 · Kompaktierung absichern.** In `concile/agy_adapter.py` und `concile/providers/oneshot_drivers.py` bei strikter Wiederaufnahme und nativen Operationen einen Wechsel auf eine gewöhnliche Texteingabe verhindern. `concile/turns/seat_turn.py` darf den Bezugspunkt nur bei bestätigter nativer Kompaktierung fortschreiben. Test in `tests/test_compact_integration.py` mit ACP-Startfehler, identischer Session-ID, normalem Text und echtem Erfolgsnachweis. Rücknahme über deaktivierte native Kompaktierung für diese Instanz, alten Bezugspunkt erhalten.
- [x] **AG4 · Nebenfrage isolieren.** In `concile/services/turns.py` und `concile/providers/acp/adapter.py` die Fork-Fähigkeit vor dem ersten Prompt prüfen. Ohne bestätigten Fork eine explizit isolierte Nebenfrage anbieten oder abbrechen. Test ohne Fähigkeit, mit Ablehnung und mit neuer Session-ID. Die Hauptsitzung erhält null Nebenfragen. Rücknahme durch Sperren des Fork-Angebots.

### 2 · P1 · Ziel und Antwort unabhängig verbuchen

- [x] **G1 / AG1 / CL-1 · Zustandsregel festlegen.** In `concile/turns/seat_turn.py` die Entscheidung aus `_checkpoint_goal` als reine Funktion ausziehen und gegen `tests/test_concile_slash_matrix.py` prüfen. Gleiche Antwort bei einem und zwei Seats durchspielen. Ein aktives Ziel bleibt offen. Ein fehlendes Abschlusssignal führt zur Klärung. Ein expliziter terminaler Status zählt genau einmal. Rücknahme mit offener Zielprüfung, keine Freitext-Heuristik als Ersatz.
- [x] **G1 · Speicherung und Freigabe trennen.** In `concile/services/turns.py`, `concile/ledger_goals.py` und `concile/turns/seat_turn.py` erfolgreiche Beiträge auch bei offenem Ziel erhalten. Test mit erfolgreichem Peer, blockiertem Peer, verspätetem Status und erneutem Öffnen. Genau ein Beitrag je Antwort, keine doppelte Abrechnung, kein zweiter Start bei ungeklärter externer Wirkung. Eine regulär beendete Arbeit ohne Zielbeleg darf den nächsten unabhängigen Seat nicht dauerhaft sperren. Rücknahme mit bestehendem Journal und manueller Klärung vor erneutem Start.
- [x] **CL-4 · Mehrere Endereignisse beurteilen.** In `concile/claude_adapter.py` den Verlauf eines echten, redigierten Mehrfachergebnisses mit dem Einmalaufruf vergleichen. Erst bei belegter Zuordnung nach Sitzung und Anfrage getrennte Ergebnisse zulassen. Widersprüchliche Resultate, Exit-Fehler und Abbruch müssen den Teilstand erhalten. Rücknahme zur jetzt eingeführten Klärung bei Mehrdeutigkeit.

Die ursprüngliche Produktfrage war, ob `/goal` ohne verifizierbaren Zielstatus überhaupt angeboten werden soll. **Umgesetzt** für reine Text-Provider ist ein klar benannter Beitrag mit manueller Zielbestätigung. Das bestehende Gruppenszenario in `tests/test_concile_slash_matrix.py` erwartete zuvor explizit `completed` für Prosa. Ein bloßes Entfernen der Ausnahme kann die Wiederherstellung und die Arbeitsplatzsperre auslösen. Daher zuerst die Zustandsregel, dann den Schreibpfad ändern.

### 3 · P1/P2 · Kontext und Rückstand

- [x] **K1 · Auszüge ausweisen.** In `concile/event_log_runs.py` je gewähltem Ereignis die Textlänge der gespeicherten, redigierten Quelle und die tatsächlich verwendeten halboffenen Zeichenintervalle erfassen. Anfang und Ende mit sichtbarer Lücke ausgeben, solange das Budget reicht. Rahmen und Kürzungsmarkierung zählen zum Budget. Prüfen mit 117.681 Zeichen, gezielter Peer-Warnung und aktueller Frage. Für den eigenen Zwischenstand bei identischer warmer Sitzung einen kurzen Hinweis mit Quellenverweis bevorzugen. Bei neuer oder unklarer Sitzung eine Wiederherstellung anbieten. Rücknahme zur bestehenden Auswahl mit sichtbarem Kürzungshinweis.
- [x] **K1 · Zustellung belegen.** In `concile/turns/seat_turn.py` nur tatsächlich gesendete Intervalle übernehmen. In `concile/event_log_rooms.py` innerhalb der bestehenden Transaktion mit gültiger Lease vereinigen. Der zusammenhängende Lesezeiger darf keine fehlenden Abschnitte überspringen. Test mit Abbruch zwischen Auswahl und Empfang, wiederholtem ACK, Wechsel der Sitzung sowie Review ohne Raumhistorie. Eine Lücke muss gezielt nachlieferbar sein. Rücknahme mit unverändertem Ursprungsereignis und konservativer erneuter Zustellung.
- [x] **K2 · Offene Anfragen auffinden.** In `_warm_backlog` in `concile/event_log_runs.py` über interne Hinweise hinweg seitenweise lesen. Aktuelle Frage sichern, bei Überlauf einen Platz für die älteste offene direkte Bitte reservieren, übrige Plätze chronologisch füllen. Im Prompt chronologisch anzeigen. Peer-Antworten derselben Runde bleiben ausgeschlossen. Test bei 11, 12, 13, 48 und 49 Einträgen, mit 48 internen Meldungen und mit zwei konkurrierenden Bitten. Messwert ist die Zahl der Turns bis zur ersten Zustellung jeder offenen Bitte. Rücknahme zur bisherigen FIFO-Auswahl mit sichtbarer Restmenge.
- [x] **K2 · Dauerhafte Lücken speichern.** Zuerst prüfen, ob komprimierte Intervalle in der vorhandenen Darstellung ausreichen. Bei zusätzlicher Persistenz nur eine nummerierte Migration in `concile/db_schema.py` verwenden. `concile/room_io.py`, Fork, Reset, Rewind und Sitzungswechsel einbeziehen. Tests für 249, 250 und 251 Bestätigungen oberhalb einer offenen Sequenz sowie frische und migrierte Datenbanken. Keine stille Verdrängung. Rücknahme über kompatiblen Leser, neue Daten erhalten und Migration vorab an einer Kopie zurückspielen.
- [x] **K1 / K2 · Kontextdetails zeigen.** In `ui/src/composer.ts` und `ui/src/transcript.ts` Quelle, Empfänger, Kürzung und offene Abschnitte anbieten. Vor dem Nachsenden Empfänger und aktuelle Sitzung prüfen. Ein erneuter Klick darf keine Doppelzustellung erzeugen. Test in Chromium mit Tastaturbedienung, Raumwechsel und erneutem Öffnen. Rücknahme durch Ausblenden der Aktion bei erhaltener Zustellhistorie.

**Beispiel für die Abnahme.** Eine offene Warnung W liegt hinter elf älteren Beiträgen. Es folgen ein großer eigener Teilstand und eine neue Frage. Im ersten Warmstart müssen die Frage und W erscheinen. Fehlende ältere Inhalte bleiben offen. Ein bestätigter Auszug aus einem eigenen Teilstand belegt ausschließlich den Auszug. Sobald die Lücken geschlossen sind, darf kein höherer bereits bestätigter Beitrag erneut erscheinen. Der Test wird mit und ohne erhaltene native Sitzung wiederholt.

### 4 · P2 · Lange Turns verständlich machen

Der [Entwurf für Langzeitaufträge](LANGZEITAUFTRAEGE.md) beschreibt die getrennte Beobachtung von Aufträgen, die über einen einzelnen Turn hinauslaufen können.

- [x] **A / B / D · Wartekarte.** `concile/turns/coordinator.py`, `ui/src/live_zone.ts`, `ui/src/transcript.ts` und die Sprachkataloge um Ziel-Run, offene Bitte, Alter, letzte fachliche Aktivität und nächste Prüfung ergänzen. Bei wiederholtem Marker im laufenden Text einmal auf fehlenden Abschluss hinweisen. Test mit 42 `continue`, aktivem Tool, Kontingentmeldung, Freigabe und gleichzeitigem Stop. Keine neue Runde aus Zwischenmarkern, keine Doppelzustellung, kein automatischer Abbruch eines aktiven Tools. Rücknahme zur einmaligen vorhandenen Eskalation.
- [x] **C7 · Fortschritt und Verbindung trennen.** In `concile/codex_adapter.py` reine Kontomeldungen getrennt von fachlichem Fortschritt erfassen. Eine simulierte Uhr mit nur Ratenupdates darf den Fortschrittswächter nicht dauerhaft zurücksetzen. Gültige Tool- oder Freigabephasen separat prüfen. Rücknahme zur bisherigen Zeitmessung mit sichtbarer Unsicherheit.
- [x] **Wiederaufnahme und Fork.** In `concile/slash/session.py`, `concile/server_dispatch.py` und `ui/src/transcript.ts` Raumkopie, bestätigten nativen Fork und neue Frage unterschiedlich benennen. Test mit gemischten Providern und teilweise fehlgeschlagenem Fork. Bei Rücknahme nur belegte Raumkopien anzeigen.

### 5 · Kosten, Fähigkeiten und Versionsdrift

Die zusätzliche Prüfung `python3 -B scripts/gen_codex_protocol.py --check` meldet auch auf `b54b023` Exit 1. Der eingecheckte Digest ist für Codex 0.171.0 generiert, lokal ist 0.177.3 installiert. Das war schon vor den Änderungen der Fall. Die Abweichung belegt für sich keinen Ausfall einer genutzten Methode. Ein bloß neu erzeugter Digest würde die Klassifizierung der Ausgabenlimits unverändert lassen.

- [x] **C5 / CL-3 · Zähler zuordnen.** In `concile/codex_adapter.py`, `concile/claude_adapter.py`, `concile/turns/seat_turn.py` und `ui/src/costs.ts` Einheit, Gültigkeitsbereich, Sitzungsgrenze und Wiederholung unterscheiden. Test mit einem kumulierten Anstieg von 0,60 auf 0,80, einem separaten Turnwert von 0,80, Reset und Fehler nach Verbrauch. Erwartete Summen 0,80 bzw. 1,40. Thread-Verbrauch darf kein eigenständiges Zielbudget erschöpfen. Rücknahme über Rohwerte, bei unsicherem Restbudget vor weiterer kostenpflichtiger Arbeit pausieren.
- [x] **C6 · Protokollvergleich.** In `scripts/gen_codex_protocol.py`, `concile/providers/codex/protocol.py` und `concile/providers/codex/session.py` die im Audit verglichenen Versionen 0.171.0 und 0.177.3 mit getrennten Fixtures prüfen. Neue Ausgabenlimits auch mit neutralem Fehlertext klassifizieren. Keine automatische Wiederaufnahme ohne bestätigte Rücksetzzeit. Erst nach den Tests den generierten Stand ändern. Rücknahme zum alten Digest bei erhaltener konservativer Fehlerklassifikation.
- [x] **C7 / AG5–6 / CL-5 · Fähigkeiten ausweisen.** In `concile/slash/info.py`, `concile/providers/slash_modes.py`, `concile/agy_adapter.py`, `ui/src/provider_panel.ts` und `ui/src/transcript.ts` angeforderte, gemeldete und unbekannte Werte trennen. Prüfen mit abweichendem Modell, unbestätigtem Effort, fehlender Freigabebrücke, Zusatzverzeichnis, Hooks und MCP. Ein gefundener Pfad ist kein Aktivitätsbeleg. Bei Rücknahme unbestätigte Angaben ausblenden.
- [x] **C7 · Paginierte Zustandsprüfung.** In `concile/codex_adapter.py` Ziel- und Kompaktierungsprüfung mit aktiver letzter Seite, älterem Endereignis, doppelter Seite und fehlendem Cursor testen. Nur bei belegter Unterstützung wechseln. Rücknahme zur bisherigen Abfrage, sofern vollständig verfügbar, sonst Klärung verlangen.

## Wie die Reihenfolge überprüft wird

| Messung | Kriterium | Was die Entscheidung ändern würde |
|---|---|---|
| Ungewollte Erweiterungen, falsche Empfänger, Steuerung eines Nachfolge-Runs | Jeweils null im geprüften Fallkatalog | Ein reproduzierbarer Wechsel nach der Vorschau zieht Option C vor |
| Als abgeschlossen markierte Ziele ohne Beleg | Null für Einzel- und Gruppenfälle | Ein belegter nativer Abschluss je CLI erlaubt automatische Bestätigung für genau diesen Pfad |
| Vollständig quittierte, nur auszugsweise gesendete Ereignisse | Null im neuen Zustellmodell | Fehlende Aussage des Transports über Empfang erfordert den Zustand „unbestätigt“ |
| Offene Bitte bei fortlaufendem Rückstand | Mindestens eine ältere direkte Bitte pro geeigneter Folgerunde, solange welche offen sind | Bei einem zu großen Beitrag den Auszug und seine Lücke ausdrücklich zeigen |
| Reaktion auf eine abgelaufene Wartefrist | Höchstens eine Eskalation je Ziel-Run, null neue Wellen nach Stop | Wenn ein aktives Tool einen Abbruch nicht bestätigt, bleibt die Wirkung ungeklärt |

Für die Prüfung reichen im Regelfall Ereignisnummern, Zeitabstände, Zustände und Zeichenlängen in isolierten Räumen. Produktionsinhalte sind dafür entbehrlich.

## Freigabe und Rücknahme

- [ ] Jede fachliche Änderung mit einer negativen und einer positiven Gegenprobe prüfen. Vor Integration Ruff, Python 3.9, TypeScript, Bundleabgleich, Sprachkataloge und die vollständige Testsuite prüfen. Ein Replay ersetzt keine Prüfung der tatsächlich installierten CLI.
- [ ] In einem isolierten Raum mit getrennten Testdaten je Provider eine zulässige Antwort, einen abgelehnten Eingriff und einen Abbruch prüfen. Vorhandene Räume und laufende Worker bleiben unberührt. Keine Rohprompts, Zugangsdaten oder fremden Transkripte für Diagnosezwecke speichern.
- [ ] Bei Regression die betroffene Funktion sperren und den zugehörigen Commit separat zurücknehmen. Beim UI-Rollback das passende Bundle mitnehmen. Keine älteren Zugriffsmodi automatisch reaktivieren. Unbekannte externe Wirkungen vor einer Wiederholung manuell klären.
