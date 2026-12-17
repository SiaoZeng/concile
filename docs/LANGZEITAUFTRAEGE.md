# Lange Aufgaben in Concile

Den Modus und das Rundenlimit wählst du oberhalb des Chats. Unter **Provider → Raumeinstellungen** legst du die Schreibreihenfolge und das Raumdesign fest. Der Wechsel zwischen Matt und Metall verändert weder laufende Aufgaben noch das Rundenlimit.

Ein langer Turn, ein Gespräch mit mehreren Runden und ein externer Prozess haben unterschiedliche Endpunkte. Prüfe zuerst, wo die Arbeit gerade läuft. So kannst du im selben Raum weiterarbeiten, ohne einen zweiten Versuch zu starten.

## Welcher Modus passt?

**Auto: Bis fertig** ist der Standard in neuen Räumen. Ein Agent kann seine eigene Arbeit ohne `@` fortsetzen oder einen anderen Agenten direkt ansprechen. Dafür brauchst du keinen Eintrag im Aufgabenarchiv und keine Nachricht zwischen den Runden. Meldet sich niemand für einen weiteren Schritt und steht keine Übergabe mehr aus, endet der Austausch. Eine normale abschließende Antwort reicht dafür aus.

**Gruppenchat** lässt die ausgewählten Agenten je nach Raumeinstellung parallel oder nacheinander antworten. Bei unabhängigen Aufgaben kann so ein zweiter Agent bereits während eines langen Turns arbeiten. Für eine weitere Antwort muss ein Agent seine Nachricht mit dem genauen `@Namen` eines anderen Agenten beginnen. **Manuell** begrenzt den Austausch auf eine Runde. Weitere Beispiele enthält der [Leitfaden zum Gesprächsablauf](GROUP-CHAT.md).

**Nächster Lauf** legt die Obergrenze fest. ∞ lässt beliebig viele Runden zu. Jede Modellanfrage kann Kosten verursachen und die jeweiligen Werkzeugrechte nutzen. Prüfe die Zugriffsrechte und setze bei Bedarf vor dem Senden eine feste Grenze. Eine echte Freigabeanfrage bleibt auch bei ∞ eine Entscheidung für dich.

Bei einer Pause setzt **Antworten** den Fokus in den vorhandenen Entwurf. Erst **Senden** schickt eine Nachricht an die angezeigten Empfänger. Eine Rückfrage wie „@schnitt Bitte bestätige die Bildrate“ richtet sich an den genannten Agenten. Neue Ergebnisse zählen auch bei einer reinen Prüfung ohne Dateiänderungen.

Ist ein Codex-Thread in einem anderen Client geöffnet, kann Concile im selben Raum mit einer geprüften Kopie bis zum letzten bestätigten Turn weiterarbeiten. Ein Hinweis im Verlauf kennzeichnet den Wechsel. Weicht der Stand ab oder läuft ein Ziel, prüfe zuerst die andere Sitzung. Entferne keine Schreibsperre von Hand.

## Woran erkenne ich den nächsten Schritt?

| Beobachtung | Sinnvolle Aktion |
|---|---|
| Ein Agent arbeitet noch mit einem Werkzeug. | Prüfe die Anzeige des laufenden Turns. Ein langes Werkzeug kann den Turn offenhalten. Vermeide einen zweiten Start desselben Vorgangs. |
| Ein Agent fragt nach einer Entscheidung. | Prüfe die genaue Frage und die betroffene Version. Antworte im Chat. Bei einer Werkzeugfreigabe nutze den zugehörigen Dialog. |
| Die Agenten haben geantwortet, doch der Export, die Berechnung oder der Build läuft extern weiter. | Prüfe die externe Referenz. Ein fertiggestellter externer Prozess allein weckt das Gespräch nicht auf. Sende bei Bedarf eine gezielte Nachfrage. |
| Die Verbindung brach nach einer Aktion ab. | Prüfe den tatsächlichen Zustand des bestehenden Versuchs, bevor du erneut startest. Auch nach Stopp kann ein externer Prozess weiterlaufen. |
| Ein früherer Hinweis meldet offene Aufgaben. | Du kannst im selben Raum eine neue Nachricht senden. Der frühere Status blockiert das Gespräch nicht. |

Eine gezielte Nachfrage kann so lauten.

> Prüft das vorhandene Ergebnis für Fassung 42 anhand der vereinbarten Kriterien. Verwendet den bestehenden Versuch und startet keinen neuen. Meldet, welche Belege noch fehlen.

Ein Auftrag an die Agenten begrenzt ihre Werkzeuge nicht technisch. Wähle für eine reine Beobachtung einen Anbieter mit durchsetzbarem Lesezugriff.

## Was belegt den Abschluss?

| Projekt | Geeigneter Beleg für denselben Versuch |
|---|---|
| Videoschnitt | Export der richtigen Schnittfassung mit geprüftem Bild und Ton |
| 3D | Vollständige, lesbare Bildfolge für die vereinbarte Szene |
| Software | Testergebnis für den geprüften Commit |
| Redaktion | Freigabe der berechtigten Person für die vorliegende Fassung |

Der Abschluss des Gesprächs ist für keinen dieser Fälle ein eigenständiger Erfolgsnachweis. Wenn eine Zieldatei, ein Prüfbericht oder eine Entscheidung fehlt, benenne das fehlende Ergebnis in deiner nächsten Nachricht. Übernimm Referenzen und technische Belege unverändert und entferne Zugangsdaten.

## Was passiert mit früheren Einträgen?

Räume mit gespeicherten Einträgen zeigen in den Anbieter-Einstellungen ein schreibgeschütztes **Aufgabenarchiv**. Dort kannst du frühere Bitten, Aufträge, Entscheidungen und gespeicherte Entwürfe nachlesen. Klappe einen Eintrag auf, um seine Referenz, den damaligen Status und vorhandene Belege zu prüfen. Lade bei Bedarf weitere Einträge nach. Das Öffnen nutzt keine Modellaufrufe.

Ein früheres „Läuft“ beschreibt den letzten erfassten Stand. Prüfe den aktuellen Zustand beim ausführenden Dienst. Eine alte Entscheidung erteilt keine neue Berechtigung. Das Archiv startet keine Gesprächsrunde. Bereits ausdrücklich zugelassene einmalige Prüfungen bleiben getrennt geplant.

Der [frühere Ablauf in 1.4.2](https://github.com/SiaoZeng/concile/blob/6967f4f12eaece88f499de7956489e299820a34f/docs/LANGZEITAUFTRAEGE.md) dient der Einordnung alter Einträge und der Rückkehr zu einer früheren Version. Die [aktuellen Prüfungen](WORK-FLOW-CHECKS.md) dokumentieren das Verhalten seit 1.5.
