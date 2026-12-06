# t3code als Vorlage für Conciles Provider-Schicht

- **Stand:** 2026-12-06. Referenz: `pingdotgg/t3code` @ `fb1e84b03` (lokal `~/gh/t3code`, Stand 2026-12-01). Concile @ `0e45d07`.
- **Bezug:** Ergänzt [REFACTORING_ASSESSMENT_2026-12.md](REFACTORING_ASSESSMENT_2026-12.md), Phase 3 und 4 (P2-1 bis P2-4, P2-6, P2-10, P2-11).
- **Methode:** Drei parallele Code-Reviews (provider-core + Pi-Referenz, orchestration-v2, Protokoll-Transport), Kernbelege stichprobenhaft verifiziert. *E* = Evidenz im Code, *I* = Inferenz.
- **Lizenz:** t3code-Quellcode steht unter MIT, Marken („T3 Code“, Logos) nicht. Muster übernehmen ist frei. Bei wörtlicher Portierung: MIT-Hinweis plus sachliche Herkunftsangabe, kein T3-Branding.

---

## 1. Kurzfazit

t3code ist bei den **Rändern** der Provider-Integration vorbildlich, nicht im Kern:

| Bereich | Urteil | Beleg |
|---|---|---|
| Adapter-Vertrag, Capabilities, Registry | **übernehmen** | `packages/provider-core/src/server/ProviderAdapter.ts` (Event-Union, typisierte Fehler), `driver.ts:132-143`, `apps/server/src/provider/builtInDrivers.ts:31-42` |
| Protokoll-Transport (JSON-RPC) | **übernehmen** | `packages/effect-codex-app-server/src/protocol.ts` (Routing :409, Termination :208, Overload :344) |
| Generischer ACP-Adapter mit Flavor-Hooks | **übernehmen** (schlank) | `packages/provider-acp/src/server/adapter.ts:454` — 0 × `agentId ===` im Kern |
| Delta-Coalescing, Transition-Policy, Replay-Tests | **übernehmen** | `ProviderTextDeltaCoalescer.ts` (164 LOC), `ProviderSessionTransitionPolicy.ts` (88 LOC), 101 Replay-Fixtures |
| Server-Orchestrator | **nicht als Vorbild** | `Orchestrator.ts` hat **18.466 LOC**, `dispatchMessage` ~2.800 LOC, `ProviderTurnStartService.start` ~2.200 LOC |
| Effect-TS-Maschinerie, Managed Installs, Remote-Manifest | **nicht übernehmen** | Overkill für ein lokales stdlib-Tool |

Leitsatz aus `docs/internals/03_providers.md`: *Orchestration und Clients lesen deklarierte Capabilities, nie Provider-Namen.* Genau das fehlt Concile (~82 Provider-String-Branches, 31 `getattr(adapter, "supports_*")`).

---

## 2. Übertragbare Muster

### M1 — Treiber-Registry, Treiber ≠ Instanz *(löst P2-1)*

- **E:** Ein `ProviderDriver` liefert `driverKind`, `metadata`, `configSchema`, `defaultConfig()`, `create(input) → ProviderInstance` (`driver.ts:132-143`). Vertrag: *„Failures become unavailable snapshots; never throw defects“*. Die gesamte Registry ist eine flache Liste (`builtInDrivers.ts:31-42`). Fehlgeschlagene Instanzen werden `kind:"unavailable"` mit Grund **und Log** (`ProviderInstanceRegistry.ts:263-430`).
- **Für Concile:** Ein `DRIVERS`-Dict ersetzt die ≥ 7 parallelen Tabellen (`_ACCESS_MODES`, `_PROVIDER_LABELS`, `_DURABLE_GOAL_PROVIDERS`, `_ACP_PROVIDERS`, `VALID_PROVIDERS`, `_adapter_for`, Konstruktor-Verdrahtung). Mehrere Instanzen pro Treiber (YAGNI) vorerst nicht, aber die Trennung kostet nichts und macht konfigurierbare ACP-Agents möglich.

### M2 — Typisierte Capabilities statt Duck-Typing *(löst P2-1)*

- **E:** `OrchestrationV2ProviderCapabilities` (`packages/contracts/src/orchestrationV2.ts:476-492`) mit Gruppen `turns`, `sessions`, `threads`, `streaming`, `context` u. a. Pi deklariert statisch mit `satisfies` (`provider-pi/src/server/adapter.ts:106-200`), also vollständig vom Compiler erzwungen. Regel: *„A capability left enabled that fails at runtime is a bug.“*
- **Für Concile:** Nur fünf Gruppen nötig (`turns`, `sessions`, `threads`, `streaming`, `context`). `terminal_quality: strong|weak|none` ist wertvoll: Es sagt dem Orchestrator, ob er dem Turn-Ende des Providers trauen darf.

### M3 — Ein Adapter-Vertrag mit Event-Strom *(löst P2-1, P2-2)*

- **E:** `ProviderAdapterV2SessionRuntime` (`ProviderAdapter.ts:774-899`): Pflicht `startTurn`, `steerTurn`, `interruptTurn`, `respondToRuntimeRequest`, `readThreadSnapshot`, `rollbackThread`, `forkThread`. Alles Weitere optional und per Capability angekündigt. Rückkanal ist **ein** typisierter Event-Strom (`ProviderAdapterV2Event`, 17 Varianten) statt Callback-Bündeln. Fehler sind getaggte Typen (`ProviderAdapterSteerRunUnsupportedError`, `…InterruptTimeoutError` usw.).
- **Terminal-Event** trägt `status`, `failure`, `threadDisposition: reusable|broken`, `promptDropped`. Damit entscheidet der Orchestrator ohne Provider-Wissen, ob die Session wiederverwendet wird.
- **Für Concile:** Ersetzt `run_turn` mit 14–29 kwargs und 5 Callbacks durch `start_turn(TurnInput, sink)`. Concile braucht ca. 8 Event-Varianten (siehe §3).

### M4 — Gemeinsamer JSON-RPC-Transport mit Handler-Isolation *(löst P2-4, P1-2)*

- **E:**
  - `routeMessage` (`protocol.ts:409`) unterscheidet Request/Notification/Response; Pending-Einträge werden auch bei Abbruch entfernt (:551).
  - Server-Requests laufen isoliert, max. 32 parallel, Überlauf → JSON-RPC `overloaded` (:344); Handler-Absturz → geloggt **und** mit `internalError` beantwortet (:352), weil der Agent sonst ewig wartet.
  - `handleTermination` läuft genau einmal: alle Pending fehlschlagen lassen, Writer schließen, Exit-Code 250 ms abwarten, stderr-Auszug (Tail 8 KiB) anhängen (:198-235).
  - ACP: Notification-Handler-Fehler isoliert und geloggt, mit Begründung *„stirbt der Reader, bleibt jede spätere Nachricht unbeantwortet“* (`effect-acp/src/_internal/shared.ts:33`). FIFO-Writer, damit `session/cancel` nie hinter `session/prompt` landet.
- **Concile heute:** Gleicher Code dreifach (Codex/Pi/ACP, ~400 LOC); Codex-Reader in `except Exception: pass` (`codex_adapter.py:578`); Delta-Callbacks synchron im geteilten Reader-Thread → Head-of-Line-Blocking über alle Seats.

### M5 — Generischer ACP-Adapter + Flavor-Hooks + Registry-Config *(löst P2-1, Feature „eigene ACP-Agents“)*

- **E:** `AcpAdapterV2Flavor` (`provider-acp/src/server/adapter.ts:454-820`) ist ein Bündel von **87 optionalen** Hooks (`promptFailure`, `permissionDisposition`, `normalizeSessionUpdate`, `buildAttachmentPrompt` …). Der gemeinsame Kern ruft nur `flavor.x?.()` mit generischem Default; **0 × `agentId ===`** im Kern (verifiziert). Unbekannte Agents laufen ohne Code: generischer Adapter, leerer Flavor. Settings: `command`, `args`, `authMethodId`, `customModels`.
- **E (Präzisierung):** Die Agent-Verzweigung verschwindet nicht, sie wird **an genau einer Stelle** gebündelt: `provider-acp-registry/src/server/adapter.ts:200-330` erkennt Agents per Registry-ID, Binary-Name (`isOpenCode`, `isAntigravityCli`) oder per `initialize`-Antwort (`isHermes`: `agentInfo.name === "hermes-agent"`, :186-188) und setzt daraus ein Flavor-Objekt zusammen.
- **Regel:** Strikte ACP-Spec-Konformität; Abweichungen eines Agents werden über Capabilities degradiert, nicht im gemeinsamen Adapter umgangen.
- **Für Concile:** `opencode`, `agy_acp`, `hermes_acp` werden Registry-Einträge statt drei hartverdrahteter Instanzen. Welche Hooks diese drei wirklich brauchen, steht in §5a.

### M6 — Schema aus Upstream statt Handparsing *(löst P2-10)*

- **E:** `effect-codex-app-server/scripts/generate.ts:16` pinnt einen Upstream-Ref und generiert Typen + Method-Maps (`meta.gen.ts`); bewusste Lücken separat in `ManualSchemas` (:70ff). ACP analog aus Release-Assets (`effect-acp/scripts/generate.ts:16,95`). Modelle für Antigravity kommen aus ACP `session/new`, nicht aus Textausgabe von `agy models` (`AntigravityProvider.ts:88-125`).
- **Für Concile, besser als t3code:** Die installierte `codex-cli 0.171.0` bietet `codex app-server generate-json-schema` (verifiziert). Ein stdlib-Generator erzeugt `TypedDict`s + `CLIENT_REQUESTS`-Map passend zur **installierten** Binary. Zur Laufzeit nur Pflichtfeld-Check plus „unbekannte Methode einmal warnen“.

### M7 — Version-Probe + Kompatibilitäts-Manifest, passive Health-Checks *(löst P2-10)*

- **E:** Mindestversionen stehen in der Policy, nicht in Treiber-Konstanten (`ProviderHost.ts:62`); Manifest mit `ranges[{range, status: supported|graceful|unsupported|broken}]` (`providerCompatibility.ts:35-109`). `--version` mit striktem Regex, Probe-Cache per Fingerprint `realpath:size:mtime:ino` (`CodexInstallation.ts:521`). Bei `broken` bricht der Status-Check ab, bevor irgendetwas gestartet wird (`provider-pi/src/server/status.ts:461-560`). Health-Probes *„must never open a session that starts MCP servers, runs hooks, or launches a login flow“*; Timeouts 4 s/10 s, Ausgabe ≤ 8 MiB.
- **Für Concile:** `_PROVIDER_MIN_VERSIONS` (heute nur Anzeige) wird zu `compat.json` und wird erzwungen. Health-Check = Binary finden + `--version`, nie einen Warm-Client spawnen.

### M8 — Fehlerklassifikation mit Redaction und Logging *(löst P1-2, P2-11)*

- **E:** `ProviderFailureClass = usage_limit | provider_error | transport_error | permission_error | validation_error | unknown` mit `{message ≤ 4096, code, retryable, resetAt?}` (`orchestrationV2.ts:1782-1810`). `makeProviderFailure` (`failure.ts:330-364`) redigiert, kürzt, läuft die Cause-Kette mit Tiefenlimit ab; Nutzer sehen nur kuratierte Texte. Native Protokoll-Logs enthalten **nie** Payload-Werte, nur Typ/Länge/Methode (`nativeProtocolLogging.ts:7-36`).
- **Für Concile:** Direkter Ersatz für die 109 stillen `except … pass`. `usage_limit` mit `reset_at` ermöglicht später Retry/Backoff.

### M9 — Zweistufiges Delta-Coalescing *(löst P1-4 Write-Amplification)*

- **E:** `ProviderTextDeltaCoalescer` puffert pro `(turnId, itemId)` den akkumulierten Text mit `dirty`-Flag, ein Timer pro Flush (50 ms), emittiert **Snapshots**, nicht Deltas (`ProviderTextDeltaCoalescer.ts:107-136`). `ProviderCommitBatch` bündelt ≤ 64 Events / 1 MiB, späterer Snapshot derselben Entity verdrängt den früheren (`ProviderCommitBatch.ts:13-20,117-143`).
- **Für Concile, wichtiger als bei t3code:** N Seats streamen parallel in **einen** SQLite-Writer. Heute wird `seat_states_json` (n × bis 136k Zeichen) alle 250 ms komplett neu serialisiert und redigiert.

### M10 — Zustandsübergänge als reine Funktionen + CAS + Attempt-Fencing *(löst P2-6)*

- **E:** `decideProviderSessionTransition` (`ProviderSessionTransitionPolicy.ts:32-88`) ist rein und liefert `reuse | switch_model_in_session | restart_and_resume | create_with_handoff | reject`. Run-Status ist eine geschlossene Union mit 10 Werten; Schreiben per CAS auf `status` + `activeAttemptId` (`EventSink.ts:558-600`), verspätete Events alter Versuche werden verworfen.
- **Lücke auch bei t3code:** Keine explizite Übergangstabelle. Concile sollte sie ergänzen.

### M11 — Steer/Interrupt/Settlement-Semantik *(löst P0-3, P1-6, Pi-Bug)*

- **E:**
  - Steer nur, wenn ein Provider-Turn des aktiven Attempts `running` ist (`Orchestrator.ts:6763-6800`); ungelesene Steers am Ende neu einreihen.
  - Interrupt-Timeout 15 s; bei Timeout `unresponsive` markieren, **nicht** still abschließen; danach max. 2 s auf das Terminal-Event warten, sonst Reparatur-Kommando (`ProviderTurnControlService.ts:331-341`).
  - Regel *„Early Stop“*: Cancel erst nach dem Turn-Started-Signal des Providers.
  - Pi: Turn-Ende nicht auf `agent_end` vertrauen, sondern `agent_settled` + `get_state`-Probe (`!isStreaming && !isCompacting && pendingMessageCount==0`), Generationszähler gegen veraltete Probes (`provider-pi/src/server/adapter.ts:2235`).
- **Concile-Bug (verifiziert):** `pi_adapter.py:920-923` erklärt den Turn 80 ms nach `agent_end` heuristisch für beendet. Das kann Auto-Retry, Compaction oder eingereihte Steers abschneiden.

### M12 — Effects mit FIFO pro Schlüssel; Löschen als Plan *(löst P0-3, P1-6)*

- **E:** Nach dem Commit claimt ein Worker Effects atomar (`UPDATE … RETURNING`) mit FIFO pro `thread_id` (`EffectOutbox.ts:349-390,590-620`). `ThreadDeletion.ts` ist ein reiner Plan: Runs abbrechen, Detach/Cleanup als Effects einreihen; FIFO garantiert, dass der Cleanup nach dem laufenden Effect kommt. Bei Prozessverlust: prozessgebundene Effects → `cancelled`, replay-sichere → `pending` (`EffectOutbox.ts:150-172`). Feste Start- und Shutdown-Reihenfolge (`serverRuntimeStartup.ts:432-485`).
- **Für Concile:** Kein volles Event-Sourcing. Eine schlanke `effects`-Tabelle mit Schlüssel `(room_id, seat)` und **Raum-Barriere** (raumweite Effects wie `delete_room` erst claimen, wenn kein Seat-Effect des Raums läuft) genügt.

### M13 — Idle-Timer mit Generationszähler *(löst Warm-Pool-Wildwuchs)*

- **E:** Session-Eintrag hält `busyTurns` + `idleGeneration`; Freigabe nur wenn nicht busy **und** Generation passt (`ProviderSessionManager.ts:1778-1830`). Ein später Timer kann keine wieder aktive Session schließen.
- **Für Concile:** Ein `SessionPool` ersetzt die drei unterschiedlich implementierten Warm-Pools (AGY LRU, Pi LRU, ACP FIFO ohne TTL).

### M14 — Replay-Fixtures aus echten Transkripten *(löst „keine Characterization-Tests“)*

- **E:** NDJSON mit `transcript_start` (Version, Launch-Args) → `expect_outbound` / `emit_inbound` / `runtime_exit`; aufgenommen per Skript gegen den echten Provider. Der Test fährt den **echten** Stack (Orchestrator, Adapter, Projektionen) auf In-Memory-SQLite; `replayGate` erzwingt Races deterministisch (`packages/provider-testing/src/replayGate.ts:3-13`). Gleiche Szenarien für alle Provider → Konformitätstest. Regel: keine Sleeps, Worker drainen.
- **Für Concile:** Voraussetzung, um `send_message` (1.916 LOC) gefahrlos zu zerlegen. Multi-Seat: ein Transkript pro Seat, Gates für Interleavings über Seats hinweg.

### Korrektur am Assessment (P0-2, Env-Vererbung)

- **E:** t3code reicht ebenfalls die **volle Host-Umgebung** weiter, plus deklaratives Overlay pro Instanz (`instanceEnvironment.ts:8-36`); fehlende Secrets machen die Instanz `unavailable`, statt mit leerem Key zu starten.
- **Konsequenz:** Eine strikte Allowlist würde Tools brechen, die Agents selbst aufrufen. Angemessen ist: **Denylist** für Credentials *anderer* Provider und interne `CONCILE_*`-Variablen, plus Overlay pro Instanz. P0-2 wird zu P1.

---

## 3. Zielbild für Concile (Python 3.9, stdlib)

### 3.1 Modulschnitt

```
concile/providers/
  base.py            # Protocols + Dataclasses: Capabilities, TurnInput, Events, ProviderFailure, Usage
  registry.py        # DRIVERS: Dict[str, ProviderDriver]; build_instance() -> Instance | Unavailable
  compat.py          # compat.json laden, probe_version(), rate()
  env.py             # instance_env(spec): Host-Env minus Denylist plus Overlay
  pool.py            # SessionPool (busy-Set, Generation, Idle-Timer)
  coalescer.py       # DeltaCoalescer (50 ms, Snapshots) -> Writer-Queue
  transport/
    jsonrpc.py       # JsonRpcConnection (M4)
    oneshot.py       # OneShotStreamRunner (Claude/Hermes/AGY-print: Watchdog, stderr-Tail)
  acp/
    adapter.py       # generischer ACP-Adapter
    flavors.py       # AcpFlavor-Dataclass + Flavors für opencode/agy_acp/hermes_acp
  codex/  claude/  pi/  agy/  hermes/   # je driver.py + adapter.py (+ _generated/ für Codex)
concile/turns/       # Zerlegung von send_message (Phase 4): plan.py, coordinator.py, seat_turn.py
```

Bestehende `concile/*_adapter.py` bleiben in der Übergangsphase als Implementierungen hinter dünnen `ProviderInstance`-Wrappern (Strangler).

### 3.2 Vertrag (Skizze)

```python
# concile/providers/base.py
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Literal, Optional, Protocol, Union

Quality = Literal["strong", "weak", "none"]

@dataclass(frozen=True)
class TurnCaps:
    interrupt: bool
    steer: bool
    steer_by_restart: bool
    queued_messages: bool
    emits_turn_started: bool
    terminal_quality: Quality

@dataclass(frozen=True)
class Capabilities:
    turns: TurnCaps
    model_switch_in_session: bool
    native_resume: bool
    fork: bool
    rollback: bool
    streams_reasoning: bool
    durable_goal: bool
    access_modes: frozenset          # nur nativ erzwungene Modi (keine Emulation)

@dataclass(frozen=True)
class TurnInput:
    room_id: str
    seat: str
    run_id: str
    attempt_id: str
    prompt: str
    attachments: List[str]
    model: Optional[str]
    effort: Optional[str]
    access_mode: str
    workspace_path: str
    native_session_id: Optional[str]
    extras: Dict[str, object] = field(default_factory=dict)  # provider-spezifisch, vom Adapter validiert

# Event-Union (~8 Varianten statt 5 Callbacks)
@dataclass(frozen=True)
class TurnStarted:      provider_turn_id: str
@dataclass(frozen=True)
class TextSnapshot:     item_id: str; text: str; reasoning: bool = False
@dataclass(frozen=True)
class ToolActivity:     item_id: str; label: str; status: str
@dataclass(frozen=True)
class RuntimeRequest:   request_id: str; kind: str; payload: dict      # approval / user_input
@dataclass(frozen=True)
class UsageReport:      usage: "Usage"
@dataclass(frozen=True)
class SessionBound:     native_session_id: str
@dataclass(frozen=True)
class SteerUpdated:     message_id: str; status: Literal["pending", "completed", "cancelled"]
@dataclass(frozen=True)
class TurnTerminal:
    status: Literal["completed", "interrupted", "cancelled", "failed"]
    failure: Optional["ProviderFailure"]
    disposition: Literal["reusable", "broken"]
    prompt_dropped: bool = False

ProviderEvent = Union[TurnStarted, TextSnapshot, ToolActivity, RuntimeRequest,
                      UsageReport, SessionBound, SteerUpdated, TurnTerminal]

class SeatSession(Protocol):
    caps: Capabilities
    def start_turn(self, inp: TurnInput, emit: Callable[[ProviderEvent], None]) -> None: ...
    def steer(self, provider_turn_id: str, message: str) -> None: ...      # raise SteerUnsupported/Declined
    def interrupt(self, provider_turn_id: str, timeout: float = 15.0) -> None: ...
    def respond(self, request_id: str, decision: str, answers: Optional[dict] = None) -> None: ...
    def close(self) -> None: ...

class ProviderDriver(Protocol):
    kind: str
    label: str
    def probe(self) -> "Snapshot": ...                 # passiv: Binary + --version, nie Session
    def open_session(self, spec: "InstanceSpec") -> SeatSession: ...
```

Regeln, die Tests absichern:

- Jeder Eintrag in `DRIVERS` hat vollständige `Capabilities` (kein `getattr`-Fallback).
- Jeder Terminal-Pfad (Abschluss, Stop, Provider-Fehler, Prozess-Exit) emittiert genau ein `TurnTerminal` und schließt offene `RuntimeRequest`s.
- `emit` darf nie im Reader-Thread blockieren: Events gehen über `queue.Queue` pro Seat in den Coalescer.
- Kein Provider-Name außerhalb von `concile/providers/` (Grep-Test).

### 3.3 Abweichungen wegen Multi-Seat

- Serialisierungsschlüssel ist `(room_id, seat)` statt `thread_id`; raumweite Aktionen sind Barrieren.
- Eine Runde = ein Prompt mit N `seat_runs`; der Rundenstatus wird **abgeleitet** („terminal, wenn alle terminal“), nicht gespeichert.
- Steer/Cancel an den Raum werden in N seat-gebundene Aktionen aufgefächert, jede an `seat_run == running` + `attempt_id` gebunden.
- Coalescing über alle Seats in **einen** Writer bringt bei Concile mehr als bei t3code.

---

## 4. Umsetzungsplan (Strangler, atomare Schritte)

Voraussetzung: Phase 0 und 1 aus dem Assessment (CI, Logging, P0-Fixes).

- [ ] **S1 — Vertrag + Registry ohne Verhaltensänderung.** Neu: `concile/providers/base.py`, `registry.py`. Je Provider ein Wrapper, der die heutigen `*_adapter.py` hinter `SeatSession` legt und `Capabilities` aus den bisherigen `supports_*`-Flags und `_ACCESS_MODES` ableitet. *Validierung:* bestehende 339 Tests grün; neuer Test „jeder Treiber hat vollständige Caps“. *Rollback:* Wrapper ungenutzt, Revert ohne Datenwirkung.
- [ ] **S2 — Replay-Harness.** Neu: `tests/replay/` (NDJSON-Format wie M14), `scripts/record_replay.py` mit Fake-`Popen`. Je Provider ein Basis-Szenario („einfacher Turn“, „Cancel“, „Steer“), aufgenommen gegen die lokal installierten CLIs. *Validierung:* Replay deterministisch, kein Sleep. *Rollback:* rein additiv.
- [ ] **S3 — Orchestrator auf Registry umstellen.** `_invoke_provider`, `_adapter_for`, Cancel/Steer/Close-Ketten in `orchestrator_turns.py`, `orchestrator_catalog.py`, `orchestrator_cancel.py`, `orchestrator.py` durch `DRIVERS`/`caps` ersetzen; parallele Tabellen in `orchestrator_common.py` löschen. *Validierung:* Replay-Szenarien + Grep-Test „keine Provider-Namen außerhalb `concile/providers/`“. *Rollback:* Revert-Commit; DB unberührt.
- [ ] **S4 — `JsonRpcConnection`.** Neu: `concile/providers/transport/jsonrpc.py`; Codex, Pi und ACP nacheinander migrieren (je ein Commit). *Validierung:* Replay + Fault-Injection (Handler wirft → Reader lebt, Request beantwortet, Log vorhanden). *Rollback:* pro Provider revertierbar.
- [ ] **S5 — Generischer ACP-Adapter + Flavors + Config.** `acp_adapter.py` → `concile/providers/acp/`; die drei Instanzen als Registry-Einträge; eigene ACP-Agents über Config (`command`, `args`, `env_overlay`). *Validierung:* Replay für opencode/agy_acp/hermes_acp unverändert. *Rollback:* Revert.
- [ ] **S6 — Compat + passive Probes + Codex-Schema.** `compat.json`, `probe_version()`, Gate beim Katalog-Load; `scripts/gen_codex_protocol.py` (aus `codex app-server generate-json-schema`) → `concile/providers/codex/_generated/`. *Validierung:* `broken`-Version führt zu „unavailable“ ohne Prozessstart. *Rollback:* Gate per Config abschaltbar, Revert.
- [ ] **S7 — `ProviderFailure` + `Usage` normalisieren.** Alle Adapter liefern `TurnTerminal.failure` und `UsageReport`; Pi-Kostensumme korrigieren. *Validierung:* Replay-Assertions auf Failure-Klasse und Token-Summen.
- [ ] **S8 — Pi-Settlement fixen.** 80-ms-Heuristik (`pi_adapter.py:920-923`) durch `agent_settled` + `get_state`-Probe mit Generationszähler ersetzen. *Validierung:* Replay „agent_end gefolgt von auto_retry“. *Rollback:* Revert.
- [ ] **S9 — `SessionPool` + `DeltaCoalescer`.** Drei Warm-Pools ersetzen; `seat_states_json`-Vollserialisierung durch Snapshot-Upserts pro Item ersetzen (Schema-Migration, setzt versionierte Migrationen aus Phase 2 voraus). *Validierung:* Perf-Test (Schreibtransaktionen pro Sekunde bei 4 streamenden Seats) vorher/nachher. *Rollback:* DB-Backup vor Migration, Downgrade = Restore.
- [ ] **S10 — Effects + Barriere (Phase 4).** Schlanke `effects`-Tabelle mit FIFO pro `(room_id, seat)`, `delete_room` als Plan; Shutdown/Start-Reihenfolge nach M12. *Validierung:* Replay mit Gate „delete_room während Seat streamt“. *Rollback:* Backup/Restore.

Danach ist `send_message` auf Planung + Effects reduziert und kann in `concile/turns/` zerlegt werden (Assessment P2-2/P2-3).

---

## 5. Bewusst nicht übernehmen (Stand nach Detailprüfung)

| t3code-Element | Was es tut | Urteil für Concile |
|---|---|---|
| Effect-TS (Layer, Fiber, Scope, Context-Services) | Strukturierte Nebenläufigkeit: garantiertes Aufräumen (Scope), Abbruch propagiert durch alle Kind-Tasks, Fehler sind Teil der Typsignatur. | **Eigenschaften ja, Bibliothek nein.** Conciles Leaks, falsche `close()`-Reihenfolge und verschluckte Fehler sind genau das Fehlen dieser Eigenschaften. Stdlib-Ersatz: `contextlib.ExitStack` pro Session, `threading.Event` als Abbruchsignal, eigene Exception-Klassen statt `except Exception: pass`. |
| Größe und Form von `Orchestrator.ts` (18k LOC) | Zentrale `decide`-Funktion für alle Commands. | **Gegenbeispiel.** Übernehmen: die Grenze decide/commit/effect, nicht die Funktionsgröße. |
| Volles Event-Sourcing mit Projections und Command-Receipts | Jede Zustandsänderung als Event, Lesemodelle daraus abgeleitet, Receipts machen Commands idempotent, Outbox für Seiteneffekte. | **Nein.** Concile hat bereits `events`, `request_dedup` (Idempotenz) und Leases. Es fehlt nur die Outbox (M12, schlank). t3code selbst kann seine Projektionen nicht aus dem Log neu bauen (begrenztes Replay-Fenster). |
| Flavor mit 87 Hooks | Siehe §5a. | **Teilweise doch nötig:** ca. 10 Hooks betreffen genau Conciles ACP-Agents; zwei davon decken echte Concile-Lücken auf. |
| Managed Binary-Installs (SHA-256-Downloads, Auto-Update, `maintenanceResolver.ts` 1.639 LOC) | t3code lädt Provider-CLIs selbst herunter, verifiziert und aktualisiert sie; Updates nur, wenn die Installation nachweislich t3code gehört. | **Nein.** Nutzer installieren per brew/npm; Concile braucht nur Erkennung + Versionssperre (M7). |
| Remote-Manifest-Refresh von GitHub zur Laufzeit | Modelllisten und Kompatibilitätsregeln ändern sich zwischen Releases ohne App-Update. | **Nein**, aber gebündeltes `compat.json` plus optionale lokale Override-Datei unter `<data_dir>`. |
| Mehrere Instanzen pro Treiber, Credential-Bindings, Continuation-Groups | Derselbe Treiber mehrfach mit eigener Config/Env, z. B. zwei Codex-Accounts. | **Neu bewertet: wahrscheinlich nützlich.** Typischer Fall: Pi einmal gegen ein Cloud-Modell und einmal gegen einen lokalen Endpoint als zwei Seats im selben Raum. Kosten gering, wenn Driver/Instance von Anfang an getrennt sind (S1). Credential-Bindings und Continuation-Groups weiterhin nicht. |
| `ProviderCommitBatch` mit Prioritäten, Starvation-Grenze, Savepoint pro Job (518 LOC) | Mehrere Writer konkurrieren um die DB; sichtbare Updates haben Vorrang. | **Nein.** Ein Writer-Thread mit einfachem Batch reicht. |
| Claude Agent SDK | Kapselt das bidirektionale `stream-json`-Kontrollprotokoll der Claude-CLI (Initialize, Permission-Callbacks, Interrupt). | **Nein, und unnötig:** Concile spricht dieses Protokoll bereits direkt (`claude_adapter.py:279-285`, `control_request` :511). Übernehmbar ist nur die Initialize-Probe ohne Prompt für Modell- und Command-Discovery. |
| Linux-cgroup-/Ownership-Records für Prozessbäume | Räumt Kindprozesse toter Server-Instanzen auf. | **Nein.** macOS, single-owner; `start_new_session` + ESRCH/EPERM-Unterscheidung genügt. |

## 5a. Das Hook-Bündel im Detail

**Was es ist:** `AcpAdapterV2Flavor` (`provider-acp/src/server/adapter.ts:454-820`) hat 87 optionale Felder. Jedes beschreibt eine Stelle, an der ein konkreter ACP-Agent vom generischen Verhalten abweicht. Ein Agent ohne Flavor bekommt überall das Spec-konforme Standardverhalten. Nicht alle Hooks sind Code; viele sind Flags (`wakeOnDetachedRequest: true`) oder Daten (`customModels`).

**Wer welche nutzt (verifiziert per Grep über die Flavor-Quellen):**

| Flavor-Quelle | Gesetzte Hooks |
|---|---|
| Antigravity (eigener Treiber über ACP) | 42 |
| ACP-Registry-Komposition (alle Registry-Agents) | 32, jeweils agent-bedingt |
| Kiro | 20 |
| fx | 15 |
| Einzeldateien `opencodeAcp.ts`, `claudeAcp.ts`, `kimiAcp.ts` … | liefern nur Hilfsfunktionen, die die Komposition einhängt |

Kein Agent braucht mehr als die Hälfte; die Summe entsteht durch viele verschiedene Agents (Grok, Kiro, Devin, Copilot, Kimi, Droid, Mistral Vibe …), die Concile nicht anbindet.

**Hook-Gruppen und Relevanz für Concile:**

| Gruppe | Beispiele | Wofür | Concile |
|---|---|---|---|
| Fortsetzung nach Turn-Ende / Hintergrundarbeit (~12) | `enablePostSettleContinuation`, `deferFinalizeForBackgroundWork`, `wakeOnDetachedRequest`, `replyEndsWithUsageUpdate`, `toolOutlivesPrompt`, `postSettleCommandHold` | Agent startet einen Hintergrundprozess; wenn der endet, antwortet der Agent **ohne** neuen Prompt erneut auf der Session. | **Nötig.** t3code setzt genau diese für `agy` und `hermes` (`provider-acp-registry/src/server/adapter.ts:298-310`). **Concile-Lücke:** `acp_adapter.py:981` verwirft jedes `session/update` ohne aktiven Turn → diese Antworten gehen still verloren. |
| Elicitation / Rückfragen (~3) | `extractElicitationForm`, `onUrlElicitation` | Agent stellt dem Nutzer eine strukturierte Frage (Auswahl oder Freitext) per `elicitation/create`. | **Nötig für opencode** (t3code: `extractOpenCodeElicitationForm`). **Concile-Lücke:** `acp_adapter.py:902-920` beantwortet jeden Server-Request außer `session/request_permission` mit `-32601` → Rückfragen von opencode werden abgelehnt, obwohl Concile `user_input`-Interaktionen bereits kennt. |
| Fehlerklassifikation (~3) | `promptFailure`, `watchPromptOutcome`, `restartRuntimeAfterPromptError` | Agent-Fehlertext → `usage_limit`/`provider_error` usw.; erkennt „stiller“ Fehlschlag bei sauberem Stop. | **Nötig**, generisch (M8); `promptFailure` gilt in t3code für alle Registry-Agents. |
| Compaction (~3) | `compactViaAdvertisedCommand`, `compactSession`, `supportsCompaction` | `/compact` nur senden, wenn der Agent es per `available_commands_update` anbietet. | **Nötig**, ein Flag. Concile hat `/compact` bereits; Gate auf angebotene Commands übernehmen. |
| Modelle / Session-Optionen (~10) | `customModels`, `alwaysSetModel`, `modelOptionArrivesLate`, `applyModelSelection`, `ownedModelOptionIds` | Agents melden Modelle und Optionen unterschiedlich spät und unter eigenen IDs. | **Teilweise:** `customModels` ja; Rest nur bei konkretem Fehlverhalten (Kiro-spezifisch). |
| Steering-Varianten (~4) | `steering`, `steersWithPrompt`, `steerPromptMeta` | Steer per eigenem Kanal, per zweitem `session/prompt` oder gar nicht. | **Einer nötig:** t3code setzt für Antigravity `steersWithPrompt`. Conciles ACP-Steer prüfen, ob es dieselbe Semantik nutzt. |
| MCP-Anbindung (~3) | `mcpOverHttp`, `deferMcpTools: "proxy"` | MCP-Server per HTTP statt stdio; Tool-Liste klein halten, nur `tool_search`/`tool_call` anbieten. | **Prüfen:** t3code setzt `deferMcpTools: "proxy"` für `agy`. Concile hat dafür eigene Lean/Full-MCP-Profile; Überschneidung klären, kein Muss. |
| Subagents (~12) | `extractSubagentUpdate`, `subagentsOutlivingPrompt`, `readSubagentTranscript` | Unter-Agents als eigene Zeitleisten darstellen. | **Nicht nötig.** Concile zeigt keine Subagent-Zeitleisten. Aber: laufende Subagents dürfen den Turn nicht vorzeitig beenden; das deckt die Fortsetzungs-Gruppe ab. |
| Permission-Feinheiten (~5) | `permissionDisposition`, `answerablePermissionOptions`, `approvalOptions` | Welche Antwortoptionen eines Agents T3 automatisch wählen darf (z. B. nie „bypass permissions“). | **Teilweise:** `answerablePermissionOptions` als Sicherheitsregel sinnvoll (nie Optionen wählen, die Rechte dauerhaft ausweiten). |
| Runtime-Neustart-Quirks (~8) | `restartRuntimeAfterInterrupt`, `cancelAfterPromptStarts`, `interruptPromptOnCancel` | Workarounds für Grok/Kiro, deren Cancel hängen bleibt. | **Nicht nötig**; nur `cancelAfterPromptStarts` als generische Regel (= „Early Stop“, M11). |
| Sonstiges (~24) | PR-Linking, Plan-Karten, Bild-Prompts für Grok, Kiro-Cloud-Config-Updates, Feedback-Upload | Produktfeatures oder Quirks von Agents außerhalb Conciles. | **Nicht nötig.** |

**Ergebnis:** Concile braucht etwa **10 der 87 Hooks**:
- `promptFailure`
- `customModels`
- `compactViaAdvertisedCommand`
- `extractElicitationForm` (opencode)
- `enablePostSettleContinuation`, `deferFinalizeForBackgroundWork`, `wakeOnDetachedRequest`, `replyEndsWithUsageUpdate` (agy, hermes)
- `steersWithPrompt` (agy)
- `answerablePermissionOptions`

Die Agent-Erkennung gehört an **eine** Stelle (Registry-Komposition); Hermes wird wie bei t3code an der `initialize`-Antwort erkannt, nicht am Konfigurationsnamen.

**Lehre:** „Nicht übernehmen“ gilt für die Breite des Bündels, nicht für sein Wissen. Die Hooks sind dokumentierte Erfahrung mit genau den Agents, die Concile anbindet, und sollten vor dem ACP-Umbau (S5) als Testfälle in die Replay-Fixtures (S2) einfließen.
