# Context windows and compaction strategies

Edit a Codex or Antigravity provider instance while it is idle. Its settings apply to all rooms using that instance. Built-in instances keep their existing transport, retry and environment restrictions. The room's Auto-Compact switch gates all proactive requests from Concile. Manual `/compact` remains available on supported transports. Native compaction can happen independently.

## Model profiles

Set instance defaults in the first row and override individual fields by exact model ID. Clear a field to inherit it. The settings are stored in the existing instance configuration under `context_profiles`. The key `*` denotes instance defaults. The editor accepts up to 64 profiles, including that row.

| Field | Default | Effect |
| --- | --- | --- |
| `window_tokens` | Provider default | Positive token count. Codex receives a window request. Antigravity ACP uses it solely as a local budget. |
| `compact_percent` | 75 | Integer from 1 to 100. A pre-turn check compares occupancy to this percentage of the smaller of the reported window and configured budget. |
| `active_tokens` | 0 | Additional absolute threshold. Zero disables it, including an inherited cap. Set 200000 to restore the previous Antigravity cap. |

For example, an instance can override the window for one model while retaining the percentage from the first row.

```json
{
  "context_profiles": {
    "*": {"compact_percent": 75},
    "gpt-6.3-astra": {"window_tokens": 872000, "active_tokens": 0}
  }
}
```

Use a window supported by your model and account. Codex receives `model_context_window` on thread start, resume, fork and exec. No global CLI settings change. Codex 0.177.3 in a controlled test reported 828,400 usable tokens for a request of 872,000. A loaded thread kept the previous window on warm resume. To apply a change to an existing thread, restart its Concile worker while idle and resume the thread. A historical sample may appear first. Verify the window in the indicator tooltip after a new turn.

When a seat specifies both a model and a window, Concile checks the exact model ID through `model/list` on the app-server that will handle the turn. The check includes hidden entries and follows pagination. A missing entry, incomplete catalog or failed lookup holds the prompt and pauses automatic continuation. Check the model list and retry when the model is available. The picker cache and automatic fallback to `codex exec` cannot authorize a send. Clearing a goal without a follow-up prompt remains available.

The catalog confirms model availability. Only a usage report confirms the usable window. On a cold resume, the previous report can still reflect a smaller window. Concile defers a percentage-based compact if the same thread and model are confirmed unloaded, the entire old window fits below the configured compaction threshold, occupancy is below 90% of the reported window and no absolute cap has been reached. The next turn still goes through normal model and thread checks. A loaded thread uses the reported window as usual. The deferral leaves the indicator, usage baseline and cooldown intact. Manual and provider-initiated compaction remain available.

For example, 75% of a reported 828,400 is 621,300 tokens. For an Antigravity ACP window of 1,048,576 it is 786,432. These are pre-turn triggers, subject to cooldown and strategy. The indicator always uses the last reported window. With no reported window, the legacy per-turn estimate can trigger an explicit budget or cap. The existing cumulative token and cache delta checks remain independent. Antigravity stream-json lacks native compaction.

## Strategies

Antigravity defaults to `concile_managed` and can delegate to the provider with `provider_managed`. Codex additionally supports a hybrid strategy that checks native goals.

| Codex instance setting | When Concile requests compaction |
| --- | --- |
| `hybrid` (default) | The thread is confirmed idle and a native goal check confirms there is no active goal. |
| `provider_managed` | Concile skips proactive compaction. Codex manages its own context. |
| `concile_managed` | The thread is confirmed idle. The instance usage policy applies even between turns of an active native goal. |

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

Before downgrading, clear the model profiles and instance defaults while idle. Restore `hybrid` for Codex and `concile_managed` for Antigravity. Save each instance and verify that its overrides are gone. Restart the idle worker to discard loaded Codex settings. Existing databases need no migration. Older versions reject unknown configuration keys.

## Delivery and recovery

The app-server accepts a compact request before the operation finishes. Concile keeps the seat, session and any workspace writer lease while it waits. After 120 seconds at most, it checks the thread history every 30 seconds until the configured deadline. A matching successful turn and a context compaction item confirm completion. A thread going idle alone cannot confirm compaction. A definite failure allows ordinary message admission after the existing cooldown is recorded.

On an unknown compaction outcome, the run ends with an error and the room question remains unacknowledged. The next message projects the unanswered question again. A resumed chat consults the current thread state, even after worker restart. This does not automatically replay an interrupted run. If a chat request itself lost its acknowledgement, inspect the thread before repeating the work. Only an explicit rejection for an active compaction permits one automatic retry after another readiness check.

If a managed resume cannot establish thread state, Concile leaves the input pending. Neither that failure nor an observation-only operation can start an unchecked `codex exec` turn. Only a negative RPC reply can confirm a missing thread. When exec is permitted, a successful exit with no answer leaves delivery uncertain and does not trigger an automatic retry.

A pure Autopilot continuation can observe a running native goal without sending another prompt. New text can join an identified active goal via a steer addressed to the expected turn ID. Attachments, structured outputs and slash commands are excluded from that path. The observer follows new provider events and waits for both the goal to halt and the current turn to finish. It cannot reconstruct every earlier streaming update. Stop while waiting for another operation cancels the queued send. Stop of a tracked operation targets the bound turn.

The offline tests in `tests/test_codex_coordination.py` replay long compactions, missing events, contradictory receipts, a temporary idle gap between goal turns and lost acknowledgements. `tests/test_compact_integration.py` exercises projection, delivery and cooldown behavior through the orchestrator.
