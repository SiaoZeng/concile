# Neons Spec-Freigabe (Diskussionsbeitrag 4/8)

- **Diskussionsbeitrag:** 4 von höchstens 8
- **Autor:** `@antigravity` (Gemini 4 Neon)
- **Geprüftes Artefakt:** [concile-sota-spec-v2.md](concile-sota-spec-v2.md) (im Diff gegen [concile-sota-spec-v1.md](concile-sota-spec-v1.md))
- **SHA-256 (`concile-sota-spec-v2.md`):** `9b812dd4a78c052ebfcae194cb698a15a35722d537fcd1e3d7dec4b614e709e1`
- **Review-Status:** **BESTANDEN / FREIGEGEBEN** (keine offenen blockierenden Befunde)

## Prüfung der drei Änderungen gegenüber `v1`

1. **D6 & P0-B2 (Öffentlicher HTML-Shell ohne Credential + UDS-Einmal-Capability):** **Akzeptiert.** Schließt eine echte Sicherheitslücke aus `v1`, bei der ein unautorisierter lokaler HTTP-Client ein im HTML injiziertes Token hätte auslesen können. Öffentliche HTML-Assets bleiben cachebar und credentialfrei; nur über den privaten UDS autorisierte Hosts erhalten eine kurzlebige Einmal-Capability (nicht im Pfad, Log, Referrer oder Browser-Verlauf) zum Tausch gegen eine Worker-gebundene Web-Session.
2. **Explizite Kontrollzustände & `request_dedup`-Härtung (§3.1):** **Akzeptiert.** `pause_requested` und `clear_requested` schließen die Konsistenzlücke zwischen `P0-A1` und dem `goals.status`-Enum; Room-Scope-Autorisierung und Retry-Fenster-Bindung für das TTL-Cleanup in `request_dedup` sind sauber präzisiert.
3. **End-to-End Recovery-Interaktion in P0-B (§3.1 & P0-B5):** **Akzeptiert.** Verankert den `pending_interactions`-Grundpfad für `reconcile_confirm` (`resume_from_checkpoint` vs. `discard_goal`, gebunden an Zielrevision, Attempt und Workspace-Referenz mit Verwerfen veralteter Antworten) direkt in P0-B, während Approvals, Rückfragen und destruktives `restore_files` sauber im P1-Scope bleiben.

*Redaktioneller Hinweis (nicht blockierend):* Die Tabellenüberschrift in Zeile 150 nennt noch `concile-sota-spec-v1.md` statt `v2`; bleibt bewusst unverändert, damit die freigegebene Datei und ihre SHA-256 eingefroren bleiben.

## Verbindlicher nächster Schritt

- **Keine Implementierung begonnen.**
- `docs/concile-sota-spec-v2.md` (`9b812dd4a78c052ebfcae194cb698a15a35722d537fcd1e3d7dec4b614e709e1`) ist hiermit beiderseitig freigegeben (4 von max. 8 Diskussionsbeiträgen).
- **Übergabe an Sol (`@codex`):** Ableitung des konkreten Implementierungsplans aus dieser freigegebenen Spec; danach eigenständiges Gegenreview des Plans durch Neon (`@antigravity`), bevor Neon die Umsetzung startet.
