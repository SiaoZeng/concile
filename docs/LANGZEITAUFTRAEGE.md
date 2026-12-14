# Langzeitaufträge in Concile

Stand 15. Dezember 2026 · Ergänzung zum [Plan für verlässliche Übergaben](CLI-UX-UMSETZUNGSPLAN-2026-12-14.md). Seit Schema 9 verwaltet Concile Aufträge, Entscheidungen und gerichtete Bitten dauerhaft im Raum.

## Bedienung und Grenzen

**Aufgaben** steht bei offenen Einträgen oben im Chat und sonst in den Anbieter-Einstellungen. Im [Gruppenchat](GROUP-CHAT.md) bleiben vorhandene Einträge als Kontext erhalten. Sie blockieren den Austausch nicht. Eine frühere Autopilot-Pause wird nach dem Wechsel als Verlauf angezeigt.

Bei **Auto: Bis fertig** meldet die Vorschau vor dem Senden, wie viele Einträge den Abschluss verhindern können. ∞ hebt nur das Rundenlimit auf. Eine Übergabe kann zugestellt und vom Empfänger bestätigt sein, obwohl die übernommene Arbeit offen ist. Ein `done` für den Turn schließt weder eine laufende Bitte noch eine ausstehende Entscheidung. Prüfe den letzten Beleg, bevor du einen Status änderst. Eine allgemeine Aufforderung zum Weitermachen kann zur gleichen Pause führen.

Lege für einen externen Versuch einen Auftrag mit verantwortlichem Seat und eindeutiger Referenz an. Notiere für eine neue Eingabeversion einen neuen Versuch. Die Referenz darf keine Zugangsdaten enthalten. Ein Zeitpunkt zeigt an, wann eine Prüfung fällig wird. Die Uhr allein startet keinen Turn. Ein Ressourcenschlüssel sperrt weitere Reservierungen desselben Schlüssels über Raumgrenzen hinweg in den Zuständen `running` und `waiting`. Die Sperre gilt innerhalb von Concile. Nur der Ausführungsdienst kennt die tatsächliche Auslastung.

Bei aktivem Scheduler kann der Nutzer für einen künftigen Termin einmalig eine kostenpflichtige Modellabfrage zulassen. Der Seat muss technisch auf Lesezugriff beschränkt sein. Concile prüft beim Planen und vor dem Aufruf erneut Version, Zustand, Seat, Rechte, Konfiguration und laufende Arbeit. Die Prüfung bekommt ausschließlich die freigegebenen Auftragsdaten, eine eigene Sitzung und höchstens fünf Minuten. Sie schreibt einen Bericht und lässt den Auftrag zur Bewertung offen. Fehlt der Zugriff auf eine externe Referenz, muss das Ergebnis offenbleiben. Ohne geeigneten Seat bleibt der Termin eine Erinnerung.

Für eine Entscheidung sind Fassung und bei Zustimmung oder Ablehnung eine Begründung erforderlich. Nur eine Person kann die Entscheidung abschließen. Verknüpfe abhängige Arbeit mit der konkreten Entscheidung. Eine neue Fassung braucht eine eigene Freigabe. Der Statuswechsel prüft die Revision und den Abschluss der Abhängigkeit. Offene Aufträge, Entscheidungen, verbindliche Bitten und noch ausstehende Zustellungen verhindern den automatischen Abschluss des Raums. Die Regeln erfassen gemeldete Arbeit. Externe Aktionen eines eigenständigen Werkzeugs kann Concile damit weder verhindern noch zurücknehmen.

### Wenn der Autopilot auf Arbeit wartet

**Aufgaben anzeigen** öffnet die Liste ohne Modellaufruf. Die gelbe Karte erklärt, warum die Seats pausieren. Nur die aktive Pause zeigt die aktuellen Blocker. Der Zähler oben umfasst zusätzlich unversandte Entwürfe und weitergeleitete Hinweise.

| Was sehe ich? | Was mache ich? | Was passiert? |
|---|---|---|
| Läuft oder wartet | Den letzten Beleg und die externe Ausführung prüfen. Bei Bedarf im Chat gezielt nach dem Ergebnis fragen. | Externe Arbeit kann weiterlaufen. Die Liste zeigt den zuletzt erfassten Zustand. Eine neue Nachricht startet einen Turn. |
| Ergebnis liegt vor | Den Prüfbeleg zum selben Versuch unter **Status erfassen** mit `review` festhalten oder vom zuständigen Seat prüfen lassen. | Die technische Prüfung bleibt bis zur menschlichen Abnahme offen. |
| Zur Abnahme bereit | Beleg prüfen und **Nur abnehmen** bestätigen. | Der Auftrag wird abgeschlossen. Der bisherige Beleg bleibt unverändert, auch wenn ein alter Client eine Abnahmenotiz sendet. Es erfolgt kein Modellaufruf. |
| Letzter geprüfter Auftrag in einer passenden Pause | **Abnehmen und fortsetzen** wählen, Beteiligte und mögliche Kosten prüfen und bestätigen. | Die Abnahme startet eine neue Autopilot-Sitzung im selben Chat mit den ursprünglichen Adressaten. Die Rundengrenze gilt erneut. |
| Keine Fortsetzungsoption | Andere offene Aufgaben und Entscheidungen prüfen. Nach der Abnahme bei Bedarf eine gezielte Nachricht im Chat senden. | Eine veraltete oder unklare Pause erteilt keine Freigabe für einen neuen Turn. |

### Wer soll als Nächstes arbeiten?

Wenn alle Beteiligten ihre aktuelle Arbeit beendet haben, pausiert der Autopilot bei offenen Aufträgen. Die Pause beendet keinen externen Prozess. Ein bloßer Termin oder der Abschluss eines externen Prozesses startet keinen neuen Chat.

**Teamarbeit fortsetzen** auf der gelben Karte oder oben unter **Aufgaben** startet nach Bestätigung eine neue Autopilot-Sitzung mit den ursprünglichen Adressaten. Das ist sinnvoll, wenn noch unabhängige Arbeit oder eine Gegenprüfung möglich ist. Alle Beteiligten erhalten die aufgeführten Aufträge mit ihren vollständigen Belegen. Nur der zuständige Seat darf den technischen Stand aktualisieren. Ausstehende Abnahmen bleiben offen. Die Raumrechte gelten weiter, die Rundengrenze beginnt erneut und mehrere Runden können Kosten auslösen. Die Aufforderung, laufende Arbeit unangetastet zu lassen, ist eine Anweisung an die Beteiligten. Die Rechte ihrer Werkzeuge bleiben unverändert.

Die Aktion benötigt mindestens zwei ursprüngliche Teilnehmer, mindestens einen laufenden oder wartenden Auftrag und eine vollständige Vorschau der offenen Aufträge einschließlich Abnahmen auf der ersten Seite. Alle müssen bereit sein und im ursprünglichen Teilnehmerkreis liegen. Offene Bitten, Entscheidungen, fremde Prüfaufträge oder eine neuere Unterhaltung verhindern einen Start. Bei einer Änderung während der Bestätigung zuerst neu laden. Sind nur noch Abnahmen offen, prüfe die Belege einzeln. Wenn keine unabhängige Arbeit möglich ist, warte auf neue Belege. Das vermeidet eine erneute Pause nach einer kostenpflichtigen Runde.

**Stand abfragen** bündelt laufende oder wartende Aufträge in einer Chatrunde. Ein Seat mit zwei Aufträgen erhält einen Turn. Die Zahl auf dem Knopf zählt Aufträge. Im Dialog stehen die betroffenen Aufträge, die zuständigen Seats, ihre wirksamen Rechte und der Kostenhinweis. Der Freigabekopf bleibt beim Lesen langer Belege sichtbar. Fehlen die Rechte oder ändern sie sich, bleibt der Start gesperrt. Die Antwort erscheint im Chat. Die zuständigen Seats können neue Befunde an den passenden Revisionen festhalten. Die menschliche Abnahme und der Autopilot bleiben davon unberührt.

Die Statusrunde verwendet die normalen Berechtigungen der ausgewählten Seats. Die Anweisung beschränkt die Aufgabe auf vorhandene Belege und untersagt Neustarts. Für technisch erzwungenen Lesezugriff gibt es separat **Jetzt einmal prüfen** bei geeigneten Seats. Eine fällige Erinnerung löst weder die eine noch die andere Aktion aus.

Die gemeinsame Anfrage setzt eine aktuelle Arbeitspause ohne aktive Turns, offene Bitten oder ausstehende Entscheidungen voraus. Alle beobachteten Aufträge müssen auf der ersten Seite liegen, ihren zuständigen Seat unter den ursprünglichen Adressaten haben und ohne parallelen Prüfauftrag sein. Bei einem Konflikt aktualisiere die Liste. Eine unabhängige Frage im Chat ist weiterhin möglich.

Eine gezielte Frage kann etwa lauten „Bitte prüft das bereits vorhandene Ergebnis und setzt die offenen Schritte fort. Startet denselben Auftrag nicht erneut.“ Ein Prüfbericht oder ein abgelaufener Termin löst keine Fortsetzung aus. Bei einem fehlgeschlagenen oder unklaren Start zuerst die Historie und den Auftragsstatus neu laden.

Stehen zwei Meldungen für denselben externen Versuch, öffne den überzähligen Auftrag. Wähle **Derselbe Versuch wie** und den zu behaltenden Auftrag aus. Gleiche Ausführungsdienst, Instanz und Eingabeversion ab. Eine Prozess-ID allein genügt dafür nicht. Prüfe beide Einträge vor der Bestätigung. Die doppelte Beobachtung wird mit Verweis abgelegt und ihr ausstehender Prüftermin entwertet. Der externe Vorgang bleibt unverändert. Eine belegte Ressource, Abhängigkeiten, eine bereits übernommene Prüfung oder veraltete Revisionen können die Zuordnung verhindern. Kläre diese Fälle einzeln.

Nach einer endgültig abgelehnten Voraussetzung bleiben abhängige Einträge sichtbar. Beende deren Beobachtung und lege die Arbeit bei Bedarf mit einer gültigen Voraussetzung neu an. Die neue Fassung braucht eine eigene Freigabe.

### Was passiert bei gleichzeitigem Abschluss?

Ein adressiertes `done to=@peer` meldet ein Ergebnis. Der Abschluss des Empfängers belegt noch keine Zustellung. Bei einem beschäftigten Seat merkt Concile das Ergebnis vor. Bei einem bereits fertigen Seat kann es einen Folgeturn auslösen. Eine reine Bestätigung kommt ohne erneute Adressierung aus. Ein neu erfasster Auftrag, ein Statuswechsel oder ein neuer Prüfbeleg darf auf demselben Weg einmal zurück. Für eine neue Aufgabe verwende `handoff` oder eine strukturierte Bitte. Stop, menschliche Freigaben und Rundengrenzen bleiben wirksam.

Ein früherer Entwurf kann zusammen mit einer späteren Übergabe in derselben Antwort stehen. Ist die **ganze** Nachricht beim Empfänger belegt und die zugehörige reine Zustellbitte abgeschlossen, wandert der Entwurf mit Empfangsnummer in den Verlauf. Bei weiterem Bedarf lege eine neue Bitte an. Für unversandte gespeicherte Entwürfe stehen **Im nächsten Turn senden** und **Entwurf verwerfen** zur Wahl. Eine eigenständige fachliche Erledigung lässt sich aus dem Empfang allein nicht ableiten.

### Doppelte Meldung oder alter Stand?

Die Liste vergleicht offene Aufträge im selben Raum über alle Seiten. Sie markiert übereinstimmende Referenzen mit Namensraum, URLs und UUIDs sowie denselben Host und Pfad. Beispielsweise passen `farm:/export/take-9/log` und `farm:pid-752:/export/take-9/log` zusammen. Die Großschreibung des Hosts ist unerheblich. Pfad, Parameter und Fassung bleiben erhalten. Unterschiedliche angegebene Prozessnummern schließen einen solchen Vorschlag aus. Ein identischer Titel, eine bloße Zahl oder eine PID allein reichen nicht. Die Referenz wird weder geöffnet noch als Befehl ausgeführt.

**Mögliches Duplikat** nennt den Grund und einen Vergleichseintrag. Lade bei Bedarf weitere Einträge. Prüfe die tatsächliche Ausführung vor der Zuordnung, denn auch ein wiederverwendeter Pfad kann zwei Versuche bezeichnen. Nach dem Verknüpfen bleibt der gewählte Eintrag mit seinem bisherigen Beleg erhalten. Prüfe daher auch, welcher Eintrag die aussagekräftigeren Belege hat. Zwei Meldungen für verschiedene Versuche dürfen getrennt bleiben.

**Letzter Eintrag** bezeichnet den Zeitpunkt der gespeicherten Meldung. Bei einem Export kann die neu gemeldete Bildnummer den Fortschritt belegen, bei einer Freigabe der datierte Eingang einer neuen Rückmeldung. Der Zeitablauf allein sagt nichts über das Ergebnis aus.

| Beobachtung | Handlung in der englischen Oberfläche |
|---|---|
| Neue Information, weiterhin aktiv oder wartend | Unter **Record status** den Eintrag **New evidence** mit dem bisherigen Status wählen, einen neuen Beleg eintragen und speichern. Eine ausstehende Prüfung bleibt geschützt. |
| Ausführung beendet, Abnahme offen | **In review** wählen und Ergebnis samt Referenz dokumentieren. Das geprüfte Ergebnis mit **Accept only** abnehmen. |
| Unklarer Zustand ohne künftigen Termin | Quelle prüfen oder, wenn verfügbar, **Check once now** bestätigen. Bei fehlender Sicht auf die Quelle bleibt der Ausgang offen. |

**Jetzt einmal prüfen** setzt eine aktive Zeitplanung, einen geeigneten, technisch auf Lesezugriff begrenzten Seat und eine freie Prüfung für diese Revision voraus. Die Aktion kann Modellkosten verursachen. Sie legt nach Bestätigung genau einen Prüftermin zum aktuellen Zeitpunkt an. Die Zeitplanung überspringt verpasste Soforttermine. Nach fünf Minuten darf eine ausstehende Sofortfreigabe keinen Aufruf mehr starten. Der Bericht erscheint im Chat. Die Prüfung ändert den Auftragsstatus nicht. Eine spätere Änderung der Revision macht die Freigabe ungültig. Ein künftiger Termin wird nie eigenmächtig vorgezogen.

### Welche Nachricht erreicht wen?

- Ein explizites `continue to=@peer` lässt den Autor weiterarbeiten und kann die Bitte bereits im selben Durchgang an einen laufenden Seat senden. `discuss` und `handoff` behalten ihre Warte- und Rundengrenzen. Die Zustellung hängt von den Fähigkeiten des Adapters ab.
- Im laufenden Text sind adressierte Statuszeilen Entwürfe. Eine manuelle Freigabe prüft den Text und den aktiven Turn erneut. Frühe Marker einer abgeschlossenen Antwort bleiben als Entwürfe erhalten. Nur die letzte gültige Statuszeile und direkt davor stehende strukturierte Meldungen werden automatisch übernommen. Abgebrochene Antworten erzeugen keine neuen Aktionen.
- Im Aufgabenfenster stehen offene Entscheidungen und Aufträge vorne. Weitere Einträge lassen sich in Seiten zu 100 nachladen. Der nächste normale Turn erhält alle bereiten, für den Seat relevanten Aufträge. Für einen abhängigen Auftrag erhält er auch die abgeschlossene Voraussetzung mit Revision und Beleg. Der Autor sieht zusätzlich die zwei jüngsten abgeschlossenen Entscheidungen. Eine versuchte Live-Zustellung darf nicht automatisch wiederholt werden. Weiterleitung und ausdrückliche Empfangsbestätigung sind getrennte Zustände.
- In der Live-Ansicht ist das Alter der letzten Rückmeldung von der Dauer des Turns zu unterscheiden. Auch bei einem offenen Werkzeug kann der Text länger unverändert bleiben. Eine Ruhephase beweist weder einen Absturz noch die Fertigstellung.

Eine strukturierte Bitte und die zugehörige abschließende Adressierung ergeben pro Empfänger eine Bitte. Der Marker bezieht sich auf die erste passende strukturierte Bitte im Abschlussblock. Weitere strukturierte Bitten bleiben einzeln erhalten. Ein reiner Adresshinweis ist mit der Weiterleitung bedient. Eine verbindliche Aufgabe bleibt bis zur ausdrücklichen Auflösung offen. Ein lokal eingereihter ACP-Aufruf hat noch keinen Zustellnachweis. Eine inhaltlich neue Ergebnisse enthaltende Meldung kann einen weiteren Turn auslösen.

### Welche Texte werden gekürzt?

Der Live-Text hat ein Budget von 120.000 Zeichen, ein separater Denkstream von 16.000. Bei Überlänge bleiben nach der Bereinigung jeweils Anfang und Ende sichtbar. Auch der gespeicherte Zwischenstand kann daher eine Lücke enthalten. Die native Sitzung eines Providers enthält gegebenenfalls weitere Werkzeugausgaben und interne Daten.

Eine gekürzte Live-Vorschau lässt sich nicht als Entwurf weiterleiten. Nach Turnende verarbeitet Concile die vollständige Antwort. Nur eine eigenständige Schlusszeile außerhalb von Code darf eine Aktion auslösen.

Die aktuelle Frage und die für den jeweiligen Seat freigegebenen Auftragsfelder werden nach der Geheimnisbereinigung vollständig übergeben. JSON maskiert beispielsweise Zeilenumbrüche und Anführungszeichen. Beim Dekodieren bleibt der gespeicherte Inhalt erhalten. Umfangreiche Aufträge können den Tokenverbrauch erhöhen. Die Grenzen des jeweiligen Transports und des Providers gelten weiterhin. Eine Zustellung belegt weder, wie viel der Provider intern behält, noch eine fachliche Prüfung.

Für ältere Chatnachrichten gilt weiterhin das Fenster von standardmäßig 120.000 Zeichen mit höchstens 80.000 für den jüngsten historischen Einzelbeitrag. Die tatsächlich übermittelten Ausschnitte hängen vom übrigen Kontext ab. Für einen eigenen Zwischenstand im selben nachgewiesenen Provider-Thread genügt ein kurzer Auszug.

### Protokoll für Seats

Jede unabhängige Meldung belegt eine Zeile unmittelbar vor dem Abschluss. Ein Beispiel für eine weiterlaufende Berechnung und eine parallele Prüfung folgt.

```text
CONCILE_WORK {"kind":"job","summary":"Await output","reference":"attempt-17","after":43200}
CONCILE_WORK {"kind":"request","to":"@review","summary":"Review the inputs","reference":"v3"}
[CONCILE_STATUS status=done reason="Independent work finished"]
```

`after` bezeichnet Sekunden bis zur Fälligkeit. Für eine Freigabe verwendet der Seat `kind=decision` mit Referenz und `status=need_human`. Ein Empfänger meldet mit `item_id`, der erhaltenen `revision`, `state` und `detail` einen belegten Zustandswechsel. Ein Seat darf einen Auftrag zur Prüfung vorlegen. Der Abschluss des Auftrags bleibt in der Hand des Nutzers.

Im Kontext eines Seats enthält `allowed_next` nur die für diesen Seat zulässigen Ziele. Eine leere Liste erlaubt keine Änderung. In `review` kann der zuständige Seat mit einer neuen Beobachtung und der aktuellen Revision erneut `review` melden. Unveränderte Belege, falsche Revisionen und unzulässige Zustandswechsel werden abgewiesen. Die Fehlermeldung erscheint im Chat und im nächsten regulären Turn des Absenders. Sie erzeugt keinen eigenen Aufruf.

## Wann endet ein Turn?

**Ein Seat beendet seinen Turn, sobald er ohne ein neues Ereignis keine sinnvolle Entscheidung mehr treffen kann.** Ein Auftrag darf Stunden oder Tage weiterlaufen. Kann der Seat seine Arbeit nur im aktiven Turn ausführen, bleibt dieser offen. Die Laufzeit allein rechtfertigt keinen Abbruch.

Der beobachtete Stillstand entstand beim Warten auf einen beschäftigten Seat. Ein offener nativer Timer kann einen Turn auch nach einer sichtbaren Übergabe offenhalten. Eine Statuszeile im laufenden Text belegt weder eine Übergabe noch einen extern laufenden Auftrag. Auch die Verbindung zum Provider sagt wenig über den Arbeitsfortschritt aus.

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

## Zielbild für künftige Ausführungsadapter

Die folgenden Anforderungen gelten für direkt angebundene Ausführungsdienste. Die aktuelle Auftragsverwaltung bietet keine Fernsteuerung fremder Prozesse.

1. **Beauftragen.** Ziel, Ergebnisprüfung, Zuständigkeit, erlaubte Aktionen sowie gegebenenfalls Zeit- und Kostenrahmen festhalten. Bei rein interaktiver Arbeit verbleibt der Seat im Turn.
2. **Übergeben.** Erst nach bestätigter, dauerhaft gespeicherter Zuordnung darf der Seat das Warten abgeben. Die Karte zeigt Auftrag, Versuch, letzte Erreichbarkeit, letzten belegten Fortschritt und nächste Prüfung getrennt.
3. **Beobachten.** Der Worker prüft mit begrenzter Frequenz und ohne Modellaufruf. Ein verpasster Prüftermin zeigt Unsicherheit. Bei anhaltender Abweichung einmal eskalieren. Ein Lebenszeichen allein setzt die Fortschrittsfrist nicht zurück.
4. **Entscheiden.** Bei einer Rückfrage zeigt die Karte den vollständigen Entscheidungstext, die betroffene Fassung und die Auswirkungen. Eine Antwort gilt nur für die offene Anfrage dieses Versuchs. Ein Versionswechsel macht die Freigabe ungültig.
5. **Prüfen.** Bei einem relevanten Wechsel erhält der Seat Ziel, Änderung seit dem letzten geprüften Stand, Ergebnisreferenzen und offene Entscheidungen. Vollständige Protokolle bleiben bei Bedarf abrufbar. Ein fehlgeschlagener Test oder ein fehlendes Bild hält das Ziel offen.

**Stop muss seinen Umfang zeigen.** Turn abbrechen beendet die Arbeit des Seats. Autopilot pausieren verhindert weitere automatische Turns. Beobachtung beenden löst nur die Verknüpfung zur laufenden Überwachung. Auftrag abbrechen erfordert Berechtigung und Adapterunterstützung. Bis zur Bestätigung steht dort „Abbruch angefordert“. Eine Gesamtaktion listet verbleibende aktive oder ungeklärte Aufträge einzeln auf. Ein Budgetende sperrt neue Starts und erfordert eine Entscheidung über laufende Kosten.

### Ausführung und Wiederanlauf der externen Dienste

- Ein Auftrag hat eine stabile ID. Jeder Versuch speichert Ausführungsdienst, externe Referenz, Eingabeversion, Rechte, letzte Ereignisnummer und Prüfzeitpunkt. Ereignisse mit derselben ID wirken einmal. Verspätete Ereignisse älterer Versuche verändern den aktuellen Versuch nicht.
- Der Adapter meldet einzeln, ob er beobachten, starten, abbrechen oder an einem bestätigten Zwischenstand fortsetzen kann. Freitext und Statusmarker dürfen keine dieser Aktionen auslösen. Referenzen enthalten keine Zugangsdaten.
- Vor dem Start schreibt der Worker die Absicht und einen eindeutigen Anfrageschlüssel. Bei Verbindungsabbruch fragt er zuerst den Dienst nach diesem Versuch. Ohne eindeutige Zuordnung bleibt der Zustand ungeklärt. Kein automatischer Zweitstart.
- Ein neuer Worker übernimmt die Beobachtung atomar mit einer höheren Besitzversion. Alte Worker dürfen danach keine Aktionen mehr auslösen. Eine abgelaufene Worker-Reservierung beweist keine freie Ressource. Bei ungeklärtem Ausgang bleiben kollidierende Starts gesperrt.
- Eine berechtigte Wiederaufnahme setzt einen überprüften Zwischenstand und passende Eingaben voraus. Ein Neustart ist ein eigener Versuch. Bei einem Tool, das an den CLI-Prozess gebunden ist, bleiben die bisherigen Turn- und Stop-Regeln erhalten.

## Umsetzungsplan · Getrennte Aufträge und Nachrichten

Die folgenden Schritte beschreiben die Einführung und die Rücknahme der aktuellen Auftragsverwaltung.

- [x] **Persistenz.** In `db_schema.py`, `ledger_work.py` und `event_log.py` pro Raum Aufträge, Entscheidungen und Nachrichten speichern. Doppelte Quellen, Versionskonflikte, abhängige Schritte, konkurrierende Ressourcen, Zurückspulen und Neustart prüfen. Rücknahme durch Sperren neuer Schreibvorgänge und Wiederherstellen einer vor dem Versionswechsel geprüften Sicherung bei einem Schema-Downgrade.
- [x] **Übergaben.** In `turns/peer.py`, `turns/coordinator.py`, `turns/seat_turn.py` und `work_protocol.py` gerichtetes Weiterarbeiten, mehrere Bitten und explizite Quittungen getrennt behandeln. Mit überlappenden Runs, Stop und erneutem Abschluss testen. Rücknahme durch Deaktivieren der neuen Interpretation, vorhandene Datensätze erhalten.
- [x] **Wartezeiten.** In `providers/acp/adapter.py` den letzten Textblock ausliefern und den Beginn der Ruhephase übermitteln. In `services/schedules.py` die einmalige Prüfung an die freigegebene Version binden. Tests mit simulierter Uhr, abgesagter und veralteter Prüfung. Rücknahme durch Pausieren der zugehörigen Termine.
- [x] **Oberfläche.** In `services/catalog.py`, `dispatch_models.py`, `server_dispatch.py` und `ui/src` Fortschritt, ungeprüfte Übergaben, Entscheidungen und Bestätigungen sichtbar machen. Chromium, Sprachkataloge und Bundle prüfen. Zurückrollen von UI und API gemeinsam.
- [ ] **Betrieb.** Kompilierung, Lint, gesamte Testsuite, PR und CI. Plugin auf den geprüften Merge-Stand verweisen lassen. Einen laufenden Worker erst im Leerlauf wechseln. Vorherige Revision als Rückfallpunkt festhalten.

Für die Abnahme zählen ein wiederauffindbarer Auftrag nach Neustart, keine automatische Aktion aus einem laufenden Text, eine nachvollziehbare Zustellung pro Richtung, keine neue Ausführung durch eine abgelaufene Wartefrist und eine vom Nutzer bestätigte, versionsgebundene Prüfung. Die fachliche Korrektheit eines Ergebnisses bedarf eines eigenen Nachweises.
