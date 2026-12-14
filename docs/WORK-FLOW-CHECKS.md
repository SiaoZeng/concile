# Review der Aufgabenoberfläche

Stand 15. Dezember 2026 · [Bedienung](LANGZEITAUFTRAEGE.md) · [Ablauffälle](../tests/formal/work_panel.json) · [Entscheidungsregel](../tests/formal/WorkGate.lean)

**Wozu?** Wer nach einer langen Pause zurückkehrt, muss erkennen können, ob ein Auftrag offen ist, ob eine Prüfung läuft und welche Aktion neue Arbeit auslöst. Eine bloße Wiederholung der Frage kann den zugrunde liegenden Zustand unverändert lassen. Ein offener Auftrag ist zugleich kein Nachweis dafür, dass ein externer Prozess noch läuft.

**Welche Alternative?** Eine reine Textänderung ließ die falsche Aktion bestehen. Eine zeitgesteuerte Wiederholung hätte ohne neue Information Modellkosten erzeugt. „Aufgaben anzeigen“ öffnet den aktuellen Aufgabenstand. Die bestätigte Statusrunde und die einmalige isolierte Prüfung haben eigene Abläufe.

## Zustände der Wartekarte

Der Graph bildet den betrachteten Ausschnitt der Bedienung ab. „Frei“ bedeutet, dass keine erfasste Verpflichtung mehr blockiert. Die Bestätigung einer doppelten Meldung setzt die fachliche Prüfung durch den Menschen voraus.

```mermaid
flowchart TD
  s0["Aufgaben"]
  s1["Beendet"]
  s2["Bestätigung"]
  s3["Frei"]
  s4["Neu lesen"]
  s5["Warten"]
  s6["Weiterarbeiten"]
  s5 -->|"Aufgaben öffnen"| s0
  s0 -->|"Schließen bei offenen Punkten"| s5
  s0 -->|"Zuordnung prüfen"| s2
  s2 -->|"Abbrechen"| s0
  s2 -->|"Revision veraltet"| s4
  s4 -->|"Aktueller Stand"| s0
  s2 -->|"Beide Revisionen gültig"| s0
  s0 -->|"Letzter Blocker geklärt"| s3
  s3 -->|"Neue Frage"| s6
  s3 -->|"Keine weitere Aufgabe"| s1
  s5 -->|"Unabhängige neue Frage"| s6
```

## Welcher Nachweis trägt welche Aussage?

| Fragestellung | Gegenprobe | Grenze |
|---|---|---|
| Löst die Karte Arbeit aus? | [Browser mit isoliertem Server](../tests/test_concile_ui_work.py) öffnet eine frühere Karte zweimal, lädt weitere Einträge, verwirft und bestätigt eine Zuordnung. Keine Frage und kein Turn. | Ein alter, bereits geladener Client muss die neue Oberfläche laden. Ein gewöhnlicher Chattext bleibt eine neue Frage. |
| Kann ein Raum zu früh schließen? | [Koordinator](../tests/test_work_flow.py) prüft eine Bitte außerhalb der Teilnehmergruppe, parallele Arbeit und zwei offene Aufträge. | Verpflichtungen gelten derzeit raumweit. Automatisches Zusammenführen nach Text, PID oder vermutetem Ziel ist ausgeschlossen. |
| Stimmen Übergabe und tatsächlicher Empfang überein? | [Aufrufgründe](../tests/test_work_wakes.py) und [Antwortprotokoll](../tests/test_work_protocol_edges.py) unterscheiden Einreihen, Weiterleitung, Projektion und Erledigung. | Ein externer Dienst kann bereits aktiv sein, bevor seine Bestätigung vorliegt. |
| Wann darf eine Freigabe wirken? | Vor dem Schreiben Lauf, Abbruch und Vorschau erneut prüfen. Gezielten Stopp nach dem Schreiben vor dem eingereihten Versand nachstellen. | Ein bereits begonnener externer Effekt lässt sich durch diese Prüfung nicht zurückholen. |
| Wie werden Abhängigkeiten und alte Termine behandelt? | [Ledger](../tests/test_work_ledger.py), [Prüftermine](../tests/test_work_checks.py) und [Migration](../tests/test_concile_migrations.py) mit veralteten Versionen, Ablehnung, Zurückspulen und übernommenen Terminen testen. | Bei unklarem Ausgang bleibt die Historie zur Klärung erhalten. |

## Reproduzierbare Regelprüfung

Die [Python-Regel](../concile/work_gate.py) prüft den Abschluss und Kandidaten für einen manuell freigegebenen Aufruf. Die normalen Turn- und Berechtigungsprüfungen bleiben zusätzlich wirksam. Der Test vergleicht alle 1.024 Eingaben mit der gespeicherten Lean-Ausgabe. Die Bitreihenfolge steht in beiden Datentypen. Eine neue Ausgabe erst nach Prüfung des fachlichen Unterschieds übernehmen.

```sh
lean +leanprover/lean4:v4.36.0 --run tests/formal/WorkGate.lean | cmp - tests/fixtures/work_gate.txt
uv run --python 3.9 --no-project --with pytest pytest tests/test_work_flow.py tests/test_work_wakes.py tests/test_work_protocol_edges.py tests/test_concile_ui_work.py -q
```

Lean 4 ist nur zur erneuten Beweisprüfung erforderlich. Die gespeicherte Tabelle und die Tests laufen ohne Lean. Ein Beweis über Eingabewerte prüft weder die korrekte Erhebung dieser Werte noch die zeitliche Reihenfolge konkurrierender Schreibzugriffe. Darum bleiben die Ablauf- und Browserprüfungen eigenständig.

**Offene UX-Probe.** Einer Testperson drei Fälle zeigen — nur Erinnerung, genehmigte Prüfung und abgelehnte Voraussetzung. Vor dem ersten Klick nach erwartetem Modellaufruf, verantwortlicher Person und nächstem Schritt fragen. Danach die tatsächliche Wirkung vergleichen. Die technische Prüfung ersetzt diese Beobachtung nicht.

**Rücknahme.** Schema 10 ist für ältere Worker zu neu. Bei einer Störung neue Aufrufe anhalten, laufende Effekte abgleichen und den aktuellen Stand sichern. Bevorzugt mit kompatiblem Code korrigieren. Eine Rücksicherung auf Schema 9 erfordert einen zuvor geprüften Sicherungsstand und Abgleich sämtlicher seitdem eingetretenen Änderungen. Niemals allein wegen eines fehlenden Empfangsnachweises erneut senden.

## Gegenprobe für mehrere Beobachtungen

Wer in den Raum zurückkehrt, braucht eine Antwort auf zwei getrennte Fragen. Gehören die Aufträge zum selben Versuch? Wie aktuell ist der letzte Beleg? Automatisches Zusammenführen würde bei einer wiederverwendeten Referenz einen echten Auftrag verbergen. Automatisches Abfragen könnte Modellkosten verursachen. Deshalb sind Vergleich, Prüfanfrage und Statusänderung eigenständige Handlungen.

```mermaid
flowchart TD
  O["Offene Aufträge"] --> M{"Passende Referenz im Raum?"}
  M -->|Ja| V["Vorschlag mit Vergleichs-ID"]
  M -->|Nein| S["Letzten Eintrag ansehen"]
  V -->|Anderer Versuch oder unklar| S
  V -->|Gleicher Versuch bestätigt| R{"Beide Revisionen gültig und Zuordnung erlaubt?"}
  R -->|Nein| O
  R -->|Ja| S
  S -->|Neue Information, Zustand unverändert| N["Neue Notiz zur gleichen Phase"]
  S -->|Quelle unbekannt| Q{"Einzelprüfung zulässig und bestätigt?"}
  Q -->|Nein| S
  Q -->|Ja| C{"Revision, Zeitpunkt, Zugriff und Raum weiterhin gültig?"}
  C -->|Nein| S
  C -->|Ja| B["Bericht prüfen"]
  B -->|Unklar| S
  B -->|Neue Beobachtung| N
  S -->|Ausführung beendet| A["Zur Abnahme"]
  N --> O
  A -->|Ergebnis akzeptiert| F["Abgeschlossen"]
```

[Referenz- und Protokolltests](../tests/test_work_observations.py) prüfen konkurrierende Prozessangaben, getrennte Räume, mehrere Seiten und veraltete Revisionen. [Prüftermine](../tests/test_work_checks.py) decken verspätete und veränderte Freigaben ab. [Browserproben](../tests/test_concile_ui_work.py) prüfen die sichtbare Begründung, eine neue Notiz und Abbrechen vor dem Modellaufruf. Eine echte fachliche Abnahme bleibt Sache des Nutzers.

Diese Ergänzung verwendet weiterhin Schema 10. Vor einer Rücknahme ausstehende Sofortprüfungen abgleichen und die zugehörigen Aufrufe auslaufen lassen. UI und Worker gemeinsam auf den vorherigen Stand zurücksetzen. Bereits erfasste Beobachtungen bleiben im bestehenden Auftragsformat lesbar.

## Wer prüft, wer nimmt ab und wer setzt fort?

**Befund.** Ein Seat sah die menschliche Abschlussoption. Der Server verwarf seinen Abschlussversuch, ohne den Grund an den Seat zurückzugeben. Die Pause blieb bestehen und die Schaltfläche zum Öffnen der Aufgaben sah wie eine Fortsetzungsaktion aus. Das lässt sich mit einem beliebigen externen Auftrag nachstellen.

**Entscheidung.** Der Seat meldet einen technischen Befund. Der Mensch entscheidet über die Abnahme und getrennt davon über neue Modellkosten. Diese Trennung lässt sich an drei beobachtbaren Größen prüfen. Beim Öffnen der Liste bleiben Auftragsrevision und Zahl der Aufrufe gleich. Bei der einfachen Abnahme steigt nur die Revision. Erst eine bestätigte Fortsetzung erzeugt eine Frage und einen neuen Lauf.

Der [ausführbare Ablauf](../tests/formal/work_acceptance.json) enthält acht Bedienfälle. Das Diagramm zeigt die sichtbaren Zustände. Die Freigabe für den eigentlichen Start prüft der Server erneut.

```mermaid
flowchart TD
  s0["Abgenommen"]
  s1["Abnahme offen"]
  s2["Auftragsliste"]
  s3["Beobachtung"]
  s4["Bestätigung"]
  s5["Fortgesetzt"]
  s6["Pause"]
  s7["Rückmeldung"]
  s6 -->|"Aufgaben anzeigen"| s2
  s2 -->|"Schließen"| s6
  s2 -->|"Status ungeklärt"| s3
  s3 -->|"Neue Frage im Chat"| s5
  s3 -->|"Beleg zur Prüfung"| s1
  s3 -->|"Unzulässige Meldung"| s7
  s7 -->|"Nächster regulärer Turn"| s3
  s2 -->|"Prüfbeleg vorhanden"| s1
  s1 -->|"Aktualisierter Prüfbeleg"| s1
  s1 -->|"Nur abnehmen"| s0
  s1 -->|"Letzte Abnahme und Fortsetzung wählen"| s4
  s4 -->|"Abbrechen"| s1
  s4 -->|"Konflikt oder neuere Aktivität"| s2
  s4 -->|"Freigabe und Start angenommen"| s5
  s0 -->|"Neue Frage im Chat"| s5
```

| Ebene | Regel und Nachweis |
|---|---|
| Rollen | [Lean](../tests/formal/WorkRoles.lean) prüft zehn Eigenschaften einschließlich der unveränderten Übernahme des Prüfbelegs. Die [Python-Gegenprobe](../tests/test_work_roles.py) vergleicht 1.188 Kontexte mit je elf Zielzuständen sowie 66 Fälle für die Übernahme des Belegs. Ein technischer Nachtrag ist dem zuständigen Seat vorbehalten. Nur Menschen können einen geprüften Auftrag abnehmen. |
| Empfang | [Rückmeldungen](../tests/test_work_feedback.py) verwenden feste Fehlergründe und die Quellnachricht. Seitenfragen, unabhängige Prüfungen und unbestätigte Zustellungen quittieren den Hinweis nicht. Maßgeblich bleibt der gespeicherte Auftrag. Die ergänzende Chatnotiz kann bei einem Absturz zwischen den Schreibvorgängen fehlen. |
| Sichtbarkeit | Die [Browserfälle](../tests/test_concile_ui_work.py) prüfen den Klick bei schmaler Ansicht, den Kostendialog, Abbrechen und veraltete Bestätigungen. Die Zähler für Prüfung und Beobachtung sind Teilmengen der Aufträge und werden nicht doppelt gezählt. |
| Fortsetzung | [Integrationstests](../tests/test_work_resume.py) prüfen konkurrierende Clients, identische Anfragen, veränderte Räume, neue Blocker und Rücknahme bei abgelehntem Start. Die Rollenbeweise allein machen keine Aussage über SQLite oder Provider. |

Der Server bindet die Bestätigung an Raum, Revision, aktive Arbeitspause, ursprüngliche Frage, Adressaten und Konfiguration. Ältere Pausen ohne Frage-ID verwenden die letzte passende Chatfrage. Der Server prüft die Ereignisfolge rückwärts bis zur Pause oder bis ein unzulässiges Ereignis den Bezug aufhebt. Markierte Einzelprüfungen zu Aufträgen des Raums und ausdrücklich bestätigte Statusrunden derselben Pause dürfen dazwischenliegen. Bei Unklarheit bleibt die normale Abnahme verfügbar. Eine Frage an einen anderen Teilnehmerkreis wird nicht automatisch um weitere Seats erweitert.

`work_update` mit `completed` und dem angebotenen `work_resume_digest` fordert beide Aktionen an. Der Wert dient dem Versionsabgleich. Die Zulassung von Abnahme, Frage und Lauf erfolgt in einer SQLite-Transaktion. Der Provider startet danach über die üblichen Berechtigungsprüfungen. Bei einem späteren Providerfehler bleibt die Abnahme gültig. Der Nutzer kann im selben Raum weiterfragen. Eine Wiederholung derselben Anfrage verwendet den vorhandenen Beleg.

```sh
lean +leanprover/lean4:v4.36.0 --run tests/formal/WorkRoles.lean | cmp - tests/fixtures/work_roles.txt
uv run --python 3.9 --no-project --with pytest pytest -q tests/test_work_{roles,feedback,resume}.py tests/test_concile_ui_work.py
```

**Rücknahme.** Schema 10 bleibt unverändert. Vor dem Zurücksetzen laufende Aufrufe und Prüfungen auslaufen lassen, Anfragen mit unbekanntem Ausgang abgleichen und UI und Worker zusammen auf den vorherigen Stand mit Schema 10 bringen. Abnahmen bleiben gespeichert. Bereits gestartete Turns nicht erneut anstoßen.

## Gleichzeitige Übergaben und gemischte Pausen

**Welche Entscheidung war falsch?** Der Planer bewertete ein früheres `done` des Empfängers als Grund, ihn bei einer neuen adressierten Abschlussmeldung zu übergehen. Bei zwei wechselseitigen Ergebnissen genügte eine Vertauschung der Abschlusszeiten, um den nächsten Empfänger zu wechseln. Eine spätere reguläre Zustellung konnte die Lücke verdecken.

**Was sieht die Person?** Ein einzelner Sammelwert für laufende und wartende Arbeit ließ weder erkennen, welche Meldung fällig war, noch ob überhaupt ein Prüftermin bestand. Bei einer Mischung aus menschlicher Abnahme und externen Aufträgen öffnete der einzige Knopf immer wieder die Liste. Ein bereits übermittelter früherer Entwurf konnte außerdem wie eine neue Bitte aussehen.

**Welche Wege wurden verglichen?** Ein Zeitgeber hat keine Kenntnis des externen Ergebnisses und eine pauschale Wiederaufnahme kann mehrere kostenpflichtige Turns erzeugen. Eine einzige, bewusst freigegebene Statusrunde an die zuständigen Seats hält Abnahme, Abfrage und Fortsetzung getrennt. Das Signal für die automatische Zustellung zwischen Seats ist die adressierte Meldung. Bei einer reinen Bestätigung endet die Kette.

### Warum die Pause wiederkehren konnte

Die Gegenprobe am Stand `97b5d94` trennt zwei mögliche Ursachen. Bei einem Zustellfehler fehlt ein Beleg über die letzte adressierte Nachricht. Im untersuchten Verlauf bestätigte der zweite Seat diese Nachricht ausdrücklich und beendete seinen Turn. Die Auswertung der zehnten Runde ergab ein Quorum. Zwei ausstehende Abnahmen und ein laufender Auftrag machten daraus `work_pending`. Weder eine Rundengrenze noch der Entwurf einer älteren Bitte lösten die Pause aus.

Der [Koordinator](../concile/turns/coordinator.py) schützt den Gesamtabschluss. Das [Aufgabenfenster](../concile/work_panel.py) muss zusätzlich zwischen einer einzelnen Statusabfrage und einer neuen autorisierten Teamaufgabe unterscheiden. Der frühere Weg über die letzte Abnahme stand bei drei offenen Aufträgen nie zur Verfügung. Die Statusabfrage adressierte korrekt nur den zuständigen Seat. Tests für beide Einzelaktionen deckten die fehlende Rückkehr zur gemeinsamen Arbeit nicht ab.

Der neue [Teamstart](../concile/work_resume.py) bindet die ursprüngliche Gruppe, Raumrechte, Pause, Aufträge und Revisionen an eine eigene Bestätigung. Der Server prüft die Bindung erneut in der Schreibtransaktion. Nur der erste gültige Start kann die alte Pause verwenden. Separate Belege für andere Seats werden gekürzt und verleihen keine Schreibrechte. Ein neuer Auftrag, ein Stopp oder eine andere Freigabe machen das Angebot ungültig. Ein Zeitgeber allein wäre kein Nachweis für neue Arbeit. Wenn alle Beteiligten direkt wieder fertig sind, bleibt die nächste Runde eine bewusste Entscheidung.

Der [Ablauf mit zwölf Bedienfällen](../tests/formal/work_relay.json) zeigt den normalen Weg, einen Konflikt und die Rückkehr aus der Pause.

```mermaid
flowchart TD
  s0["Abgenommen"]
  s1["Aufgaben"]
  s2["Aufträge prüfen"]
  s3["Bestätigung"]
  s4["Eine Chatrunde"]
  s5["Einmalige Rückgabe"]
  s6["Parallele Arbeit"]
  s7["Pause"]
  s8["Team bestätigen"]
  s9["Vorgemerkt"]
  s10["Weiterarbeit"]
  s11["Zustellung"]
  s6 -->|"Ergebnis an beschäftigten Seat"| s9
  s6 -->|"Ergebnis an fertigen Seat"| s11
  s9 -->|"Empfang bereits belegt"| s2
  s9 -->|"Andere Antwort kam zuerst"| s11
  s11 -->|"Reine Bestätigung"| s2
  s11 -->|"Neuer verbuchter Befund"| s5
  s5 -->|"Erneutes done an bisherigen Seat"| s2
  s11 -->|"Ausdrücklicher Folgeauftrag"| s10
  s2 -->|"Keine Verpflichtungen"| s10
  s2 -->|"Externe Arbeit offen"| s7
  s7 -->|"Aufgaben anzeigen"| s1
  s1 -->|"Schließen"| s7
  s7 -->|"Erinnerung fällig"| s7
  s7 -->|"Teamarbeit fortsetzen"| s8
  s1 -->|"Teamarbeit fortsetzen"| s8
  s8 -->|"Geändert oder abgebrochen"| s7
  s8 -->|"Team und Kosten bestätigt"| s10
  s7 -->|"Stand abfragen"| s3
  s1 -->|"Stand abfragen"| s3
  s3 -->|"Veraltet oder abgebrochen"| s7
  s3 -->|"Kosten und Rechte bestätigt"| s4
  s4 -->|"Kein neuer Beleg"| s7
  s4 -->|"Prüfbeleg eingegangen"| s1
  s1 -->|"Abnahme mit Restarbeit"| s7
  s1 -->|"Letzten Auftrag abnehmen"| s0
  s1 -->|"Letzte Abnahme und Fortsetzung bestätigt"| s10
```

| Prüfung | Erwartung und Grenze |
|---|---|
| [Empfängerregel](../tests/formal/DoneRelay.lean) | Sieben Beweise und 16 Vergleichsfälle. Die Zahl noch möglicher Schritte sinkt pro Pfad bei festem Teilnehmerkreis. Das Modell umfasst weder Provider noch den ganzen Koordinator. |
| [Asynchrone Übergabe](../tests/test_done_relay.py) | Beide Reihenfolgen, gleichzeitige Antworten, dritter Seat, echte neue Arbeit, bereits bestätigter Empfang und Abbruch. Ein verbuchtes Ergebnis bleibt auch bei identischer Begründung von einer bloßen Bestätigung unterscheidbar. Weitere Revisionsnummern allein setzen den Stillstandszähler nicht zurück. Eine Folge aus Bestätigungen endet. |
| [Früherer Entwurf](../tests/test_work_drafts.py) | Vollständige Projektion, richtige Richtung, identischer Ursprung und Abschluss der finalen Zustellbitte müssen zusammenpassen. Der Server prüft erneut beim Freigeben. Bei unsicherem Empfang bleibt eine menschliche Entscheidung möglich. |
| [Teamstart](../tests/test_work_team.py) | Die ursprüngliche Gruppe kann unabhängige Aufgaben übernehmen. Die Bestätigung einer Statusabfrage reicht dafür nicht aus. Auftragsrevisionen und Freigaben bleiben erhalten. Wenn alle wieder fertig sind, wartet die neue Pause auf eine neue Entscheidung. |
| [Statusabfrage](../tests/test_work_review_round.py) | Die Prüfsumme bindet Raum, Zugriffe, Teilnehmer, Auftragsrevisionen und Pause. Zwei gleichzeitige Freigaben starten zusammen eine Runde. Veraltete Daten dürfen keine Frage hinterlassen. Die ursprünglichen Teilnehmer bleiben für eine spätere Fortsetzung erhalten. |
| [Bedienung](../tests/test_concile_ui_work.py) | Browser mit 390 Pixel Breite, echte HTTP-Schnittstelle und simulierte Provider. Zähler berücksichtigen den ganzen Raum. Hinweise zu Terminen auf der Karte beziehen sich auf die erste Seite. Kein externer Prozess wird per Uhrzeit als erfolgreich eingestuft. |

```sh
lean +leanprover/lean4:v4.36.0 --run tests/formal/DoneRelay.lean | cmp - tests/fixtures/done_relay.txt
uv run --python 3.9 --no-project --with pytest pytest -q tests/test_done_relay.py tests/test_work_{drafts,review_round,team,wakes}.py tests/test_concile_ui_work.py
```

**Betrieb und Rücknahme.** Die Änderung verwendet Schema 10 und benötigt keine Umschreibung alter Sitzungen. Bereits beendete Runden werden nicht rückwirkend gestartet. Vor einer Rücknahme Aufrufe auslaufen lassen, unbestätigte Anfragen abgleichen und UI und Worker gemeinsam auf die vorige Schema-10-Fassung zurücksetzen.

## Was bleibt bei der Abnahme erhalten?

Die bisherige Eingabe hatte zwei Bedeutungen. Bei einer neuen Beobachtung war sie der technische Beleg. Bei einer Abnahme konnte dieselbe Eingabe den geprüften Text überschreiben. Die Abnahme bestätigt nun die gelesene Revision. Ein Feld erscheint für neue Belege oder eine begründungspflichtige Entscheidung. Eine Eingabe zu einer zwischenzeitlich geänderten Revision bleibt im offenen Dialog zum Kopieren erhalten. Schließen verwirft lokale Eingaben.

### Wer erhält welchen Inhalt?

| Aktion | Adressaten und Wirkung |
|---|---|
| Nur abnehmen | Speichert den Abschluss mit dem bisherigen Beleg. Kein Modellaufruf. |
| Abnehmen und fortsetzen | Die ursprünglichen Adressaten erhalten den abgenommenen Auftrag mit dem freigegebenen Beleg. |
| Teamarbeit fortsetzen | Die ursprünglichen Teilnehmer sehen die bestätigten Aufträge. Nur der zuständige Seat kann den technischen Stand aktualisieren. |
| Stand abfragen | Nur die zuständigen Seats erhalten ihre bestätigten Aufträge in einer Chatrunde. |
| Einmal prüfen | Ein geeigneter Seat sieht den freigegebenen Auftrag in einer isolierten Sitzung mit Lesezugriff. |

Der [Ablauf mit acht Fällen](../tests/formal/work_evidence.json) trennt den Versand einer Bitte von der Bestätigung einer kostenpflichtigen Aktion. Gestartet bedeutet hier, dass Concile den Start angenommen hat. Ob der Provider den Turn abschließt, ist separat zu prüfen.

```mermaid
flowchart TD
  s0["Abgenommen"]
  s1["Aufgaben"]
  s2["Entwurf"]
  s3["Freigabe"]
  s4["Gestartet"]
  s5["Offen"]
  s6["Prüfbeleg"]
  s7["Verlauf"]
  s8["Warteschlange"]
  s1 -->|"Vollständige Zustellung belegt"| s7
  s1 -->|"Entwurf offen"| s2
  s2 -->|"Im nächsten Turn senden"| s8
  s2 -->|"Verwerfen"| s7
  s1 -->|"Ergebnis prüfen"| s6
  s6 -->|"Nur abnehmen und bestätigen"| s0
  s6 -->|"Abnehmen und fortsetzen"| s3
  s1 -->|"Team oder Status wählen"| s3
  s3 -->|"Rechte fehlen oder Daten geändert"| s5
  s3 -->|"Abbrechen"| s5
  s3 -->|"Umfang und Kosten bestätigt"| s4
```

### Wie lässt sich ein Verlust erkennen?

- [Auftragskontext](../tests/test_work_full_context.py) dekodiert die JSON-Daten aus den Prompts der simulierten Provider und vergleicht die Felder von 17 Aufträgen einschließlich Sonderzeichen mit dem gespeicherten Stand. Bei 101 Aufträgen fehlt die vollständige Vorschau. Es gibt keine pauschale Teilfreigabe. Bei 100 Aufträgen bleibt die Auswahl auch nach 65 Prüfmeldungen möglich.
- [Aktuelle Frage](../tests/test_context_coverage.py) prüft eine Frage über 160.000 Zeichen außerhalb der jüngsten zwölf Nachrichten und konkurrierende Zusatzanweisungen. Ein historischer Ausschnitt bleibt als solcher gekennzeichnet.
- [Einmalige Prüfung](../tests/test_work_checks.py) kontrolliert die signierte Anfrage und den tatsächlichen Eingang beim simulierten Provider einschließlich Einrückung, Zeilenumbrüchen und über 160.000 Zeichen. [Abnahme](../tests/test_work_resume.py) prüft auch alte Clients mit ausgefülltem Notizfeld.
- [Browser](../tests/test_concile_ui_work.py) prüft die getrennte Anzeige von Rechten und Belegen, blockierte Starts, Änderungsrennen, Entwürfe und Quittungen. Diese Tests messen weder native Kontextkompression noch Kosten bei echten Modellen.

Für eine Rücknahme gilt weiter Schema 10. Vor dem Rückwechsel ältere Clients auf Kompatibilität mit langen Feldern prüfen. Eine ältere Version kann solche Daten beim nächsten Versand oder bei einer expliziten Nachbereinigung wieder kürzen. Bestehende Lücken aus früheren Versionen lassen sich aus den verbleibenden Textstücken allein nicht schließen.
