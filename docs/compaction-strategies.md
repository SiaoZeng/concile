# Codex compaction strategies

In the provider instance editor, edit the built-in Codex instance and choose a compaction strategy. This setting applies across rooms using that instance. Save while the instance is idle. The existing adapter and its thread bindings stay in place. Retry settings and environment overrides remain locked.

Room Auto-Compact controls whether Concile considers proactive compaction. When enabled, Concile first checks its existing usage threshold and cooldown. The strategy only affects eligible automatic requests. A manual `/compact` remains available in every mode. Codex can still compact internally.

| Instance setting | When Concile requests compaction |
| --- | --- |
| `hybrid` (default) | The thread is confirmed idle and a native goal check confirms there is no active goal. |
| `provider_managed` | Concile skips proactive compaction. Codex manages its own context. |
| `concile_managed` | The thread is confirmed idle. The room's usage policy applies even between turns of an active native goal. |

An active thread, a missing status or an inconsistent history prevents automatic compaction in all modes. A skipped attempt leaves the usage baseline and retry cooldown untouched. Input delivery has its own readiness checks.

## Comparison

The RPC replay in [test_compaction_strategy.py](../tests/test_compaction_strategy.py) counts `thread/compact/start` requests for identical thread snapshots after the room threshold is met. The adapter runs against deterministic protocol responses without starting a live agent.

| Snapshot | Hybrid | Provider managed | Concile managed |
| --- | ---: | ---: | ---: |
| Idle, no native goal | 1 | 0 | 1 |
| Idle, active native goal | 0 | 0 | 1 |
| Idle, goal lookup times out | 0 | 0 | 1 |
| Busy | 0 | 0 | 0 |
| Thread state unknown | 0 | 0 | 0 |

Use the [compaction report](compaction-report.md) to compare the frequency and latency of Concile's automatic requests over similar workloads. The replay establishes dispatch behavior only. It cannot measure context retention or provider-internal compaction costs. To evaluate those, run identical tasks in isolated sessions, compare retained decisions against a fixed checklist and record provider-side compactions and total latency separately.

Other drivers retain their existing behavior. The provider must advertise native compaction for Concile to request it. Extending hybrid mode to another driver requires trustworthy busy and goal observations and a correlated completion signal.

## Native queue assessment

The [checked-in protocol digest](../concile/providers/codex/_generated/app_server_protocol.py) lists queue methods from the experimental Codex CLI 0.171.0 schema. Comparing the regular and experimental schemas from CLI 0.177.1 revealed that only the experimental schema exposes `ThreadQueueAddParams` and `ThreadQueueStartParams`. To repeat the comparison, use distinct output directories.

```sh
codex app-server generate-json-schema --out stable
codex app-server generate-json-schema --experimental --out experimental
```

The add response identifies a queued submission. The start response identifies the resulting turn. The schema alone gives no guarantee that retrying after a lost acknowledgement deduplicates a submission or that Stop cancels a pending start. Concile therefore keeps its own per-seat queue and delivery accounting. Adopting the native queue would require negotiated availability, durable mapping between submissions and room events, and tests for disconnects, cancellation and restarts.

## Rollback

Select `hybrid` and save while idle before downgrading to a version that lacks the setting. This clears the override and restores the original empty Codex configuration. Existing databases need no migration. Older versions reject unknown configuration keys.

## Delivery and recovery

The app-server accepts a compact request before the operation finishes. Concile keeps the seat, session and any workspace writer lease while it waits. After 120 seconds at most, it checks the thread history every 30 seconds until the configured deadline. A matching successful turn and a context compaction item confirm completion. A thread going idle alone cannot confirm compaction. A definite failure allows ordinary message admission after the existing cooldown is recorded.

On an unknown compaction outcome, the run ends with an error and the room question remains unacknowledged. The next message projects the unanswered question again. A resumed chat consults the current thread state, even after worker restart. This does not automatically replay an interrupted run. If a chat request itself lost its acknowledgement, inspect the thread before repeating the work. Only an explicit rejection for an active compaction permits one automatic retry after another readiness check.

If a managed resume cannot establish thread state, Concile leaves the input pending. Neither that failure nor an observation-only operation can start an unchecked `codex exec` turn. Only a negative RPC reply can confirm a missing thread. When exec is permitted, a successful exit with no answer leaves delivery uncertain and does not trigger an automatic retry.

A pure Autopilot continuation can observe a running native goal without sending another prompt. New text can join an identified active goal via a steer addressed to the expected turn ID. Attachments, structured outputs and slash commands are excluded from that path. The observer follows new provider events and waits for both the goal to halt and the current turn to finish. It cannot reconstruct every earlier streaming update. Stop while waiting for another operation cancels the queued send. Stop of a tracked operation targets the bound turn.

The offline tests in `tests/test_codex_coordination.py` replay long compactions, missing events, contradictory receipts, a temporary idle gap between goal turns and lost acknowledgements. `tests/test_compact_integration.py` exercises projection, delivery and cooldown behavior through the orchestrator.
