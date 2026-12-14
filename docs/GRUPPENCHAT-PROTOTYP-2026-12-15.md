# Wie geben Agenten einander das Wort?

Isolierter Versuch vom 15. Dezember 2026 auf Basis von `0386742`. Der produktive Worker, seine Räume und das Plugin bleiben unverändert.

## Gesprächsregel

**Ein Turn ist ein abgeschlossener Beitrag eines Agenten.** Ein Gespräch kann nach einer einzigen Nutzernachricht viele Turns umfassen. Alle Beiträge gehören zum gemeinsamen Verlauf. Jeder Agent sieht den Verlauf beim nächsten Aufruf.

| Absender und Beitrag | Wer kommt dran? |
|---|---|
| Mensch schreibt an die Gruppe | Alle aktiven Agenten einmal in Sitzreihenfolge. Jeder sieht die vorherigen Antworten. |
| Mensch beginnt mit einem oder mehreren Namen | Nur die Genannten in der angegebenen Reihenfolge. |
| Agent beginnt mit genau einem `@namen` | Der Adressat bekommt einen Turn. Wer bereits ansteht, kommt nur einmal dran. |
| Agent schreibt gewöhnlichen Text, auch mit einer späteren Erwähnung | Der Beitrag ist für alle lesbar. Er fordert keine weitere Antwort an. |
| Agent beginnt mit `@user` | Der Mensch liest mit. Das kann eine Frage oder ein Ergebnis sein. Bereits angefragte Agenten behalten ihren Turn. |
| Ungültige Adresse, Selbstaufruf oder mehrere verschiedene Adressaten eines Agenten | Der Versuch meldet `invalid_target` und startet keinen weiteren Aufruf. |

```mermaid
flowchart TD
  U["Nachricht an die Gruppe oder an bestimmte Agenten"] --> Q["Antworten vormerken"]
  Q --> P{"Noch jemand an der Reihe?"}
  P -->|Ja| A["Ein Agent liest den Verlauf und antwortet"]
  A --> M{"Beginn der Antwort"}
  M -->|"@agent"| Q
  M -->|"@user"| H["Beitrag für den Menschen anzeigen"]
  H --> P
  M -->|"Normaler Text"| P
  P -->|Nein| R["Keine weiteren Agentenaufrufe"]
```

**Nur für eine neue Bitte das Wort weitergeben.** Ein Dank kann als „Danke, @beta“ öffentlich im Raum stehen. „@beta Danke“ wäre nach der Syntax eine Aufforderung. Der Router errät keine Absichten. Der [Test](../tests/test_group_chat_prototype.py) mit abwechselnd „@beta Danke“ und „@alpha Gern“ zeigt, dass auch streng serielle Aufrufe zyklisch sein können. Das ist ein konstruiertes Gegenbeispiel. Die Grenze von vier CLI-Aufrufen je Eingabe schützt das Versuchsbudget. Bei einer weiteren Anforderung zeigt das Skript `limit` an. `idle` bedeutet nur, dass niemand mehr ansteht.

## Beobachtungen mit echten CLIs

Ein Nutzerauftrag führte im seriellen Versuch zu drei Beiträgen im selben Gespräch. Codex bat Claude per `@claude` um die Rechnung mit der Kennung `CLIP-3`. Claude gab 40 zurück und bat Codex per `@codex` um die Gegenprobe. Codex veröffentlichte das Ergebnis mit `40 × 24 = 960` und der Kennung. Dann war Ruhe. Auf die nächste Frage zur Formatwahl bat Claude per `@user` um die Entscheidung. Das belegt die Übergabe. Beide hatten den Verlauf vor sich, eine blinde unabhängige Prüfung war es daher nicht.

### Erster Vergleich

Im ersten Durchlauf begannen Antworten auf Gruppenfragen parallel. Beide Varianten nutzten pro Aufruf einen frischen Claude-Code-Prozess mit Haiku. Die Vergleichsseite verwendete den Concile-Koordinator im Modus `complete` in einem temporären Raum mit eigenem Eventlog und ausgetauschtem CLI-Transport. Die Messung zählt Aufrufe und die Summe der an die CLI übergebenen Eingabezeichen. Interne CLI-Anweisungen, Token und Kosten wurden nicht gemessen.

| Aufgabe | Chat · Aufrufe / Zeichen | Complete · Aufrufe / Zeichen | Ergebnis |
|---|---:|---:|---|
| 192 Bilder mit 24 Bildern/s | 2 / 866 | 4 / 9.698 | Jeweils zweimal korrekt 8 Sekunden. In Complete lösten zwei gegenseitige adressierte Done-Meldungen zwei weitere Bestätigungen aus. Ende mit `quorum_done`. |
| Gegenprüfung 17 × 19 mit `FR-17/A` | 1 / 514 | 4 / 15.001 | Chat verfehlte die Übergabe. Complete erreichte Beta, fragte aber nach einem vermeintlichen Dokument. |
| Hochformat oder Querformat | 1 / 472 | 1 / 2.068 | Beide fragten den Menschen. |

Alpha setzte die Adresse der Gegenprüfung an den Beginn des zweiten Absatzes. Die Anweisung „start your message“ wurde auf „Only the FIRST word of your entire reply“ präzisiert und ein Beispiel ergänzt. In drei anschließenden Einzelproben mit 17 × 19, 960 / 24 und 128 × 8 gab es jeweils genau zwei Aufrufe und die richtigen Ergebnisse. Die Kennungen `FR-17/A` und `CLIP-3` blieben erhalten. Die kleine Stichprobe belegt keine allgemeine Zuverlässigkeit.

### Wiederholung mit seriellen Chat-Turns

| Aufgabe | Chat · Aufrufe / Zeichen | Complete · Aufrufe / Zeichen | Beobachtung |
|---|---:|---:|---|
| 192 Bilder | 2 / 1.027 | 4 / 11.406 | Beta sah Alphas Antwort im Chat. In Complete legte Alpha für das korrekte Ergebnis eine Entscheidung an. Der Koordinator endete mit `work_pending`. |
| Gegenprüfung | 2 / 1.414 | 2 / 5.761 | Im Chat meldete Beta 323 und die korrekte Kennung an `@user`. In Complete deutete Beta die Kennung als fehlende Quelle und der Koordinator endete mit `stagnation`. |
| Formatwahl | 1 / 513 | 1 / 2.068 | Beide fragten nach dem gewünschten Format. |

Der serielle Versuch meldete anfangs bei jedem `@user` ein `need_human`. Die fertige Gegenprüfung widerlegte diese Regel. Deshalb bleibt der Text sichtbar und der Router leitet aus der Adresse keinen Entscheidungsbedarf mehr ab. Die beiden Fälle sind als Regressionstests hinterlegt. Die Zahlen stammen aus der Messung vor dieser letzten Korrektur.

## Wiederholen

Die [Routingtests](../tests/test_group_chat_prototype.py) brauchen keine Anbieter. Die zwei Modi des [CLI-Versuchs](../scripts/live_group_chat.py) verwenden vorhandene Logins und können Kosten verursachen. Nur synthetische Eingaben verwenden. Der Verlauf wird bei jedem Aufruf nach der üblichen Geheimnisfilterung vollständig neu übermittelt. Alle Teilnehmer können auch adressierte Nachrichten lesen. Keine Zugangsdaten oder privaten Projekte einfügen.

```sh
uv run --python 3.9 --no-project --with pytest pytest -q tests/test_group_chat_prototype.py
python3 scripts/live_group_chat.py --compare
python3 scripts/live_group_chat.py --chat
```

`--compare` führt die drei festgelegten Proben mit der aktuellen Gesprächsregel und dem bisherigen Koordinator aus. Die Modellantworten sind variabel. `--chat` nutzt Codex und Claude Code in temporären Arbeitsverzeichnissen mit deaktivierten Werkzeugen für die Probe. Je Zeile eine Nachricht eingeben und mit `/quit` beenden. Beispiel für eine Rückgabe an den ersten Sprecher.

```text
@codex Lass Claude 960/24 ausrechnen und dich mit dem Ergebnis um die Gegenprobe bitten. Prüfe anschließend das Ergebnis selbst und gib der Gruppe das gemeinsame Ergebnis mit der Kennung CLIP-3 zurück.
```

## Schlussfolgerung und Grenzen

Für ein gewöhnliches Gespräch reichen in diesen Beispielen ein gemeinsamer Verlauf und das explizite Weitergeben des Wortes. Ein neues Modell muss keine Abschlussmeldungen auswerten. Der Versuch zeigt auch den Preis der Reihenfolge. Der nächste Sprecher wartet auf seinen Vorgänger und kennt dessen Antwort. Für eine unabhängige Erhebung oder stundenlange parallele Arbeit wäre das eine andere Anforderung.

Der [Prototyp](../scripts/group_chat.py) ist auf kurze Gespräche ohne Werkzeuge begrenzt. Er prüft weder persistente Sitzungen und Wiederaufnahme noch reale Langläufer, Antigravity, Berechtigungswechsel oder Freigaben. Eine Chat-Adresse erteilt keine Berechtigung. Vor einer Übernahme müssen insbesondere Abbruch, Zustellung während eines langen Turns und Wiederanlauf im echten Worker geprüft werden. Der Versuch ändert keine produktiven Pfade und erfordert keine Datenmigration. Zum Beenden genügt das Schließen des Testprozesses.
