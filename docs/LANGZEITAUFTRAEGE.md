# Langzeitaufträge in Concile

Entwurf vom 14. Dezember 2026 · Ergänzung zum [Plan für verlässliche Übergaben](CLI-UX-UMSETZUNGSPLAN-2026-12-14.md). Umgesetzt ist die Korrektur der Pausenkarte. Die hier beschriebene Auftragsverwaltung ist ein Vorschlag.

## Wann endet ein Turn?

**Ein Seat beendet seinen Turn, sobald er ohne ein neues Ereignis keine sinnvolle Entscheidung mehr treffen kann.** Ein Auftrag darf Stunden oder Tage weiterlaufen. Kann der Seat seine Arbeit nur im aktiven Turn ausführen, bleibt dieser offen. Die Laufzeit allein rechtfertigt keinen Abbruch.

Der beobachtete Stillstand entstand beim Warten auf einen beschäftigten Seat. Warum dessen Turn so lange offenblieb, ist ungeklärt. Eine Statuszeile im laufenden Text belegt weder eine Übergabe noch einen extern laufenden Auftrag. Auch die Verbindung zum Provider sagt wenig über den Arbeitsfortschritt aus.

| W-Frage | Entscheidungsregel |
|---|---|
| Wer ist verantwortlich? | Ein Auftrag gehört zu einem Raum und einem Ziel. Ein benannter Seat prüft das Ergebnis. Nur ein autorisierter Ausführungsdienst darf die Arbeit steuern. |
| Was läuft wo? | Der Adapter liefert eine überprüfbare Referenz auf den konkreten Versuch. Ein bereits laufender, fremder Auftrag bleibt ausschließlich beobachtbar. |
| Was darf parallel laufen? | Freie Aufgaben ohne offene Abhängigkeit oder Ressourcenkonflikt. Ein unabhängiger Seat darf weiterarbeiten. Eine raumweite Pause bleibt bindend. |
| Worauf warten wir? | Auf einen Zustand des Dienstes, ein prüfbares Zwischenergebnis, eine Entscheidung oder einen vereinbarten Prüftermin. |
| Wann ist das Ziel erreicht? | Wenn die vereinbarten Prüfungen für genau diese Ergebnisversion bestanden sind und alle erforderlichen Freigaben vorliegen. |

## Ein Ablauf für verschiedene Projekte

| Projekt | Auftrag und Fortschritt | Ergebnis und Prüfung |
|---|---|---|
| Videoschnitt | Export einer Schnittfassung, optional verarbeitete Dauer | Datei derselben Fassung, Bild und Ton geprüft, Abnahme offen |
| 3D | Einzelbild lokal oder Bildfolge auf einer Renderfarm, fertige Frames | Erwartete Frames vollständig, lesbar und der richtigen Szene zugeordnet |
| Coding | CI-Lauf für eine Revision, beendete Schritte | Alle geforderten Tests für denselben Commit bestanden |
| Redaktion | Externe Freigabe einer Textfassung, Fortschritt unbekannt | Entscheidung der berechtigten Person zu genau dieser Fassung |

Der Kern kennt Abhängigkeiten, Zeit, Zustände, Versionen und optionale Ressourcen. Einheit, Messung und Ergebnisprüfung kommen aus dem jeweiligen Adapter oder von der zuständigen Person. Kein Prozentwert ohne bekannte Gesamtmenge. Ein reservierter Ausgabepfad, eine Schnittprojektdatei, ein Lizenzplatz und ein Rechenknoten können gleichermaßen exklusiv sein.

## Was sieht der Nutzer?

1. **Beauftragen.** Ziel, Ergebnisprüfung, Zuständigkeit, erlaubte Aktionen sowie gegebenenfalls Zeit- und Kostenrahmen festhalten. Bei rein interaktiver Arbeit verbleibt der Seat im Turn.
2. **Übergeben.** Erst nach bestätigter, dauerhaft gespeicherter Zuordnung darf der Seat das Warten abgeben. Die Karte zeigt Auftrag, Versuch, letzte Erreichbarkeit, letzten belegten Fortschritt und nächste Prüfung getrennt.
3. **Beobachten.** Der Worker prüft mit begrenzter Frequenz und ohne Modellaufruf. Ein verpasster Prüftermin zeigt Unsicherheit. Bei anhaltender Abweichung einmal eskalieren. Ein Lebenszeichen allein setzt die Fortschrittsfrist nicht zurück.
4. **Entscheiden.** Bei einer Rückfrage zeigt die Karte den vollständigen Entscheidungstext, die betroffene Fassung und die Auswirkungen. Eine Antwort gilt nur für die offene Anfrage dieses Versuchs. Ein Versionswechsel macht die Freigabe ungültig.
5. **Prüfen.** Bei einem relevanten Wechsel erhält der Seat Ziel, Änderung seit dem letzten geprüften Stand, Ergebnisreferenzen und offene Entscheidungen. Vollständige Protokolle bleiben bei Bedarf abrufbar. Ein fehlgeschlagener Test oder ein fehlendes Bild hält das Ziel offen.

**Stop muss seinen Umfang zeigen.** Turn abbrechen beendet die Arbeit des Seats. Autopilot pausieren verhindert weitere automatische Turns. Beobachtung beenden löst nur die Verknüpfung zur laufenden Überwachung. Auftrag abbrechen erfordert Berechtigung und Adapterunterstützung. Bis zur Bestätigung steht dort „Abbruch angefordert“. Eine Gesamtaktion listet verbleibende aktive oder ungeklärte Aufträge einzeln auf. Ein Budgetende sperrt neue Starts und erfordert eine Entscheidung über laufende Kosten.

## Ausführung und Wiederanlauf

- Ein Auftrag hat eine stabile ID. Jeder Versuch speichert Ausführungsdienst, externe Referenz, Eingabeversion, Rechte, letzte Ereignisnummer und Prüfzeitpunkt. Ereignisse mit derselben ID wirken einmal. Verspätete Ereignisse älterer Versuche verändern den aktuellen Versuch nicht.
- Der Adapter meldet einzeln, ob er beobachten, starten, abbrechen oder an einem bestätigten Zwischenstand fortsetzen kann. Freitext und Statusmarker dürfen keine dieser Aktionen auslösen. Referenzen enthalten keine Zugangsdaten.
- Vor dem Start schreibt der Worker die Absicht und einen eindeutigen Anfrageschlüssel. Bei Verbindungsabbruch fragt er zuerst den Dienst nach diesem Versuch. Ohne eindeutige Zuordnung bleibt der Zustand ungeklärt. Kein automatischer Zweitstart.
- Ein neuer Worker übernimmt die Beobachtung atomar mit einer höheren Besitzversion. Alte Worker dürfen danach keine Aktionen mehr auslösen. Eine abgelaufene Worker-Reservierung beweist keine freie Ressource. Bei ungeklärtem Ausgang bleiben kollidierende Starts gesperrt.
- Eine berechtigte Wiederaufnahme setzt einen überprüften Zwischenstand und passende Eingaben voraus. Ein Neustart ist ein eigener Versuch. Bei einem Tool, das an den CLI-Prozess gebunden ist, bleiben die bisherigen Turn- und Stop-Regeln erhalten.

## Schrittweise Einführung

- [ ] **1 · Beobachtung beweisen.** In `concile/jobs.py` und `tests/test_jobs.py` Zustandsübergänge mit simulierter Uhr und aufgezeichneten, anonymisierten Ereignissen prüfen. 24 Stunden Wartezeit, 12 Stunden ohne Messwert, doppeltes Ende, verlorene Verbindung und späte Freigabe müssen ohne Modellaufrufe oder Starts auskommen. Rücknahme durch Entfernen des isolierten Moduls.
- [ ] **2 · Wiederanlauf absichern.** In `concile/db_schema.py` die nächste freie Migration registrieren und `concile/ledger_jobs.py` mit `concile/ledger_leases.py` verbinden. Zwei Worker, Schlafmodus und Prozessverlust zwischen Absicht und Bestätigung testen. Bei Rücknahme Beobachtung deaktivieren und additive Tabellen erhalten.
- [ ] **3 · Karten nur zum Lesen ausliefern.** In `concile/services/catalog.py`, `ui/src/types.ts`, `ui/src/live_zone.ts` und `ui/src/transcript.ts` belegte Zustände anzeigen. Sprachkataloge und UI-Build aktualisieren. In Chromium lange Fragen, unbekannte Dauer und mehrere Aufträge prüfen. Bei Rücknahme Karten ausblenden.
- [ ] **4 · Gezielt fortsetzen.** In `concile/worker.py`, `concile/scheduler.py`, `concile/turns/coordinator.py` und `concile/ledger_interactions.py` nur betroffene Seats wecken. Gleichzeitigen Stop, neue Eingaben, alte Freigaben und mehrfach gemeldeten Abschluss testen. Höchstens ein automatischer Turn pro entscheidungsrelevantem Wechsel. Rücknahme durch Abschalten des automatischen Aufweckens.
- [ ] **5 · Steuerung separat freigeben.** In `concile/dispatch_models.py`, `concile/server_dispatch.py` und `concile/turns/effects.py` erlaubte Aktionen je Adapter anbinden. Ausstehende und verweigerte Abbrüche, konkurrierende Ausgaben und verlorene Startbestätigungen testen. Bei Rücknahme neue Aktionen sperren und laufende Versuche weiter beobachten.

**Erster Praxistest.** Je einen existierenden Export, Renderauftrag und CI-Lauf sowie eine manuelle Freigabe ausschließlich beobachten. Erfolg bedeutet null Doppelstarts, null unbeabsichtigte Abbrüche, keine Modellaufrufe allein zum Warten und eine korrekte Zuordnung nach Worker-Neustart. Erst danach automatische Fortsetzung einzeln aktivieren.
