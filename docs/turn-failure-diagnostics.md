# Tracing a failed Codex turn

The worker records failed Codex app-server turns and failed thread checks as
`turn_failure` lines in the private rotating log. With default settings, run

```sh
grep 'turn_failure ' ~/.concile/logs/concile.log
```

The JSON after the marker includes the room, run and seat. Match these to the
terminal notice in the room. The run's seat state also retains
`failure_diagnostics` when INFO logging is disabled or the file rotates.
Room exports include seat state. Review any export before sharing it.

| Field | Interpretation |
| --- | --- |
| `stage`, `provider_code` | A failed turn carries the known app-server error name. `unreported` means no code was supplied. `unknown` means the value was outside the supported protocol. A local check such as `thread_state_unknown` has a separate stage. |
| `projected_seqs`, `projected_ranges` | Complete room events and partial excerpts prepared by Concile. Ranges use character positions in the stored redacted text, with the end excluded. |
| `context_confirmed` | The adapter confirmed delivery of this projection. A false value leaves delivery unconfirmed. |
| `turn_identified`, `resuming` | The failure carried a native turn ID, and the attempt requested an existing session, respectively. |
| `recent_items` | Up to 12 matching item starts and completions, timed in milliseconds from tracker creation or the latest native goal child. Only recognized item types are recorded. |
| `autopilot_round`, `duration_ms`, `failure_class` | Round if automated, total seat duration and Concile's failure classification. |

Check adjacent runs in chronological order. A handoff followed by a thread
check with no confirmed context or turn ID can explain the final pause while
the earlier run contains the provider rejection. The timeline establishes
order only. A policy code alone does not identify a triggering passage or
explain the provider's internal decision.

The diagnostic record omits prompt text, tool arguments, outputs, credentials
and native identifiers. It adds no provider calls. Existing conversation
messages, partial answers and error text remain subject to the usual room
storage rules.
