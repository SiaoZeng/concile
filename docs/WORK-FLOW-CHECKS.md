# Gespräch und Aufgabenarchiv prüfen

Seit Concile 1.5 steuert ein früherer Aufgabenstatus keine normale Unterhaltung mehr. Das zentrale Prüfkriterium lautet, ob bei identischen Antworten, Einstellungen und Zugriffsrechten dieselben Agenten in derselben Reihenfolge angesprochen werden, auch wenn der Raum alte Aufträge enthält.

## Gegenprobe

Ein früherer Raum konnte nach einer bestätigten Übergabe mit einer allgemeinen Arbeitspause enden. Die letzte Antwort meldete den Abschluss des Agenten. Anschließend prüfte der Koordinator sämtliche offenen Einträge im Raum und ersetzte den Abschluss durch `work_pending`. Eine erneute Aufforderung zum Weitermachen konnte dieselben Einträge wiederfinden.

Der [Integrationstest](../tests/test_auto_chat.py) verwendet einen eigenen Testraum mit einem wartenden Auftrag, zwei übernommenen Bitten und einer offenen Entscheidung. Der erste Agent meldet weiteren Arbeitsbedarf ohne Adressierung und schließt im nächsten Turn ab. Der Test prüft die tatsächliche Anzahl der Aufrufe, den Abschlussgrund, den Inhalt der Prompts und die unveränderten Archivdaten.

```mermaid
flowchart TD
    A[Raum öffnen] --> B{Aktion}
    B -->|Archiv öffnen| C[Gespeicherte Einträge laden]
    C --> D[Lesen und schließen]
    D --> A
    B -->|Nachricht senden| E{Modus}
    E -->|Manuell| F[Eine Runde]
    E -->|Gruppenchat| G[Weitere Antwort nur bei direkter Ansprache]
    E -->|Bis fertig| H[Dialog anhand von Antworten und Übergaben fortsetzen]
    H -->|Entscheidung nötig| I[Rückfrage anzeigen]
    H -->|Alle fertig| J[Gespräch beendet]
    H -->|Stopp, Fehler oder Grenze| K[Grund und verfügbaren Stand anzeigen]
```

## Wirkung und Nachweis

| Fall | Erwartetes Ergebnis | Test |
|---|---|---|
| Neuer Raum, geänderte Einstellung und Abzweigung | Neue Räume verwenden „Bis fertig“ und ∞. Gespeicherte Einstellungen bleiben erhalten. | [Raumvorgaben](../tests/test_group_chat.py) |
| Import einer fremden Unterhaltung | Der neue Raum bleibt manuell und schreibgeschützt. | [Import](../tests/test_concile_room_io.py) |
| Weitere eigene Arbeit ohne Nennung eines Agenten | Eine ausdrücklich angeforderte Folgerunde kann starten. Eine abgeschlossene Antwort beendet den eigenen Beitrag. | [Auto](../tests/test_auto_chat.py) |
| Direkte Übergabe | Der Empfänger erhält die Bitte einmal. Der Raum bekommt keinen neuen Aufgabeneintrag. | [Auto](../tests/test_auto_chat.py) |
| Archiv in einem Raum mit vielen Einträgen | Die Seiten bleiben auf den gewählten Raum beschränkt. Große Belege bleiben vollständig abrufbar. | [Archiv](../tests/test_work_archive.py) |
| Ein veralteter Client sendet eine frühere Aufgabenaktion | Die Anfrage schlägt fehl. Es entsteht weder ein Auftrag noch ein Modellaufruf. | [Archiv](../tests/test_work_archive.py) |
| Menschliche Rückfrage, Stopp und fehlender Fortschritt | Die übrigen Stoppsignale bleiben wirksam. | [Autopilot](../tests/test_concile_autopilot.py) |

Die Tests verwenden lokale Daten und kontrollierte Antworten. Für einen Nachweis am realen Projekt sind zusätzlich die tatsächlich empfangenen Antworten und das Ergebnis beim ausführenden Dienst zu prüfen. Die [Bedienungsanleitung](LANGZEITAUFTRAEGE.md) enthält Beispiele für lange Aufträge. Die [historische Prüfung für 1.4.2](https://github.com/SiaoZeng/concile/blob/6967f4f12eaece88f499de7956489e299820a34f/docs/WORK-FLOW-CHECKS.md) enthält die damaligen Entscheidungsregeln, Flussdiagramme und Lean-Nachweise.
