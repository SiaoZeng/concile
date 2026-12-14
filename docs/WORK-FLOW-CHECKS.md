# Review der Aufgabenoberfläche

Stand 14. Dezember 2026 · [Bedienung](LANGZEITAUFTRAEGE.md) · [Ablauffälle](../tests/formal/work_panel.json) · [Entscheidungsregel](../tests/formal/WorkGate.lean)

**Wozu?** Wer nach einer langen Pause zurückkehrt, muss erkennen können, ob ein Auftrag offen ist, ob eine Prüfung läuft und welche Aktion neue Arbeit auslöst. Eine bloße Wiederholung der Frage kann den zugrunde liegenden Zustand unverändert lassen. Ein offener Auftrag ist zugleich kein Nachweis dafür, dass ein externer Prozess noch läuft.

**Welche Alternative?** Eine reine Textänderung ließ die falsche Aktion bestehen. Eine zeitgesteuerte Wiederholung hätte ohne neue Information Modellkosten erzeugt. Die Wartekarte öffnet daher ausschließlich den aktuellen Aufgabenstand. Die ausdrücklich genehmigte einmalige Prüfung hat einen eigenen Ablauf.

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
| Rollen | [Lean](../tests/formal/WorkRoles.lean) prüft sieben Eigenschaften. Die [Python-Gegenprobe](../tests/test_work_roles.py) vergleicht 1.188 Kontexte mit je elf Zielzuständen. Ein technischer Nachtrag ist dem zuständigen Seat vorbehalten. Nur Menschen können einen geprüften Auftrag abnehmen. |
| Empfang | [Rückmeldungen](../tests/test_work_feedback.py) verwenden feste Fehlergründe und die Quellnachricht. Seitenfragen, unabhängige Prüfungen und unbestätigte Zustellungen quittieren den Hinweis nicht. Maßgeblich bleibt der gespeicherte Auftrag. Die ergänzende Chatnotiz kann bei einem Absturz zwischen den Schreibvorgängen fehlen. |
| Sichtbarkeit | Die [Browserfälle](../tests/test_concile_ui_work.py) prüfen den Klick bei schmaler Ansicht, den Kostendialog, Abbrechen und veraltete Bestätigungen. Die Zähler für Prüfung und Beobachtung sind Teilmengen der Aufträge und werden nicht doppelt gezählt. |
| Fortsetzung | [Integrationstests](../tests/test_work_resume.py) prüfen konkurrierende Clients, identische Anfragen, veränderte Räume, neue Blocker und Rücknahme bei abgelehntem Start. Die Rollenbeweise allein machen keine Aussage über SQLite oder Provider. |

Der Server bindet die Bestätigung an Raum, Revision, aktive Arbeitspause, ursprüngliche Frage, Adressaten und Konfiguration. Ältere Pausen ohne Frage-ID verwenden die letzte passende Chatfrage. Der Server betrachtet höchstens 64 Ereignisse nach der Pause einschließlich der Pause selbst. Markierte Prüfungen desselben Auftrags dürfen dazwischenliegen. Bei Unklarheit bleibt die normale Abnahme verfügbar. Eine Frage an einen anderen Teilnehmerkreis wird nicht automatisch um weitere Seats erweitert.

`work_update` mit `completed` und dem angebotenen `work_resume_digest` fordert beide Aktionen an. Der Wert dient dem Versionsabgleich. Die Zulassung von Abnahme, Frage und Lauf erfolgt in einer SQLite-Transaktion. Der Provider startet danach über die üblichen Berechtigungsprüfungen. Bei einem späteren Providerfehler bleibt die Abnahme gültig. Der Nutzer kann im selben Raum weiterfragen. Eine Wiederholung derselben Anfrage verwendet den vorhandenen Beleg.

```sh
lean +leanprover/lean4:v4.36.0 --run tests/formal/WorkRoles.lean | cmp - tests/fixtures/work_roles.txt
uv run --python 3.9 --no-project --with pytest pytest -q tests/test_work_{roles,feedback,resume}.py tests/test_concile_ui_work.py
```

**Rücknahme.** Schema 10 bleibt unverändert. Vor dem Zurücksetzen laufende Aufrufe und Prüfungen auslaufen lassen, Anfragen mit unbekanntem Ausgang abgleichen und UI und Worker zusammen auf den vorherigen Stand mit Schema 10 bringen. Abnahmen bleiben gespeichert. Bereits gestartete Turns nicht erneut anstoßen.
