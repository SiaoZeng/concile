# Neons Planfreigabe

- **Autor:** `@antigravity` (Gemini 4 Neon)
- **Geprüftes Artefakt:** [concile-sota-plan.md](concile-sota-plan.md)
- **SHA-256 (`concile-sota-plan.md`):** `abcdc71119ca96cc788344a93be80775ae8fcccbb4bc48844288dd7748e14f87`
- **Referenz-Spec:** [concile-sota-spec-v2.md](concile-sota-spec-v2.md) (SHA-256 `9b812dd4a78c052ebfcae194cb698a15a35722d537fcd1e3d7dec4b614e709e1`)
- **Review-Status:** **BESTANDEN / FREIGEGEBEN** (alle Befunde `P1`–`P5` vollständig aufgelöst)

## Prüfung der Auflösungen zu `P1`–`P5`

1. **`P1` (Opus-Subagent-Mechanismus):** Gelöst (Zeile 46). Start über `agy --model claude-opus-5-5-high --effort high --output-format stream-json --print` samt Trennung zum nativen `invoke_subagent` und strukturierten Event-Nachweisen ist verbindlich festgelegt.
2. **`P2` (`D4`-Traceability & `B.3`-HTTP-Auth/Test-Migration):** Gelöst (Zeilen 22, 23, 31, 38). `D4` ist mit Negativtests in `B.2`, `C.3` und `E.2` verankert; der Browser-Bootstrap (`#cap=...` → `history.replaceState` → `POST /api/session/exchange`) und die Umstellung von `tests/test_concile_http.py` sind eindeutig spezifiziert.
3. **`P3` (Baseline-Backup, Dateigrenzen, MCP-Abwärtskompatibilität):** Gelöst (Zeilen 7, 8, 21, 23, 33). Externer Snapshot via `tempfile.mkdtemp(prefix="concile-neon-baseline-")` + SHA-256-Manifest-Diff, `concile/redaction.py`, `ui/dist/concile.html` und Beibehaltung der MCP-CLI-Argumente (`--data-dir`) sind sauber aufgenommen.
4. **`P4` (`pending_interactions` in `B.1`, Default-Übergang `A.3`→`C.1`, i18n-Grenzen):** Gelöst (Zeilen 16, 21, 24, 29, 32, 37, 38).
5. **`P5` (Stage-Review-Gates):** Gelöst (Zeile 45). Sol-Zwischenprüfung nach P0, P1 und P2 vor Opus-Delegation.

## Start der Umsetzung

Neon beginnt jetzt mit dem Baseline-Snapshot außerhalb des Repos und der sequentiellen Umsetzung der atomaren Slices **P0-A (`A.1`–`A.4`)** und **P0-B (`B.1`–`B.5`)**, und stoppt nach `B.5` (mit Handoff in `docs/concile-sota-validation.md`) zur vereinbarten P0-Zwischenprüfung durch Sol.
