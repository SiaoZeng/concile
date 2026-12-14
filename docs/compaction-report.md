# Automatic compaction metrics

Run the read-only developer report against a Concile database. The optional window covers the last N × 24 hours ending when the report starts.

```sh
python3 scripts/compaction_report.py /path/to/concile.db --days 7
```

The JSON report groups automatic compaction notes by driver and strategy across rooms. It excludes chat content, seat names, error text and session identifiers. Unknown or missing labels appear as `unknown`.

- `attempts` counts recorded outcomes. `confirmed` counts successful compactions, and `unconfirmed` includes failures and unresolved outcomes. A local timeout alone cannot establish that the provider stopped.
- `attempts_per_day` divides attempts by the requested number of days. It is null for full history. Compare windows with similar traffic and strategy exposure.
- `p50_ms` and `p95_ms` are nearest-rank percentiles of elapsed time observed by Concile across all outcomes. `timed` gives the sample size. Legacy notes without timing still contribute to counts. Percentiles are null without samples.

This measures Concile-initiated automatic compactions only. Manual commands, skipped attempts, provider-internal compactions and operations without an outcome note are outside its scope. A strategy that delegates all compaction to the provider may therefore have no row. Use provider telemetry to evaluate its internal work.

## Reconciling context and usage

The composer shows the most recent provider sample (`last.totalTokens`) against the effective context window. A resumed thread already contains earlier turns and tool results. A visible answer can encompass many model calls with repeated input. Compare the last sample before and after a turn to measure the change in context. Compaction or a session change can shrink it.

For cumulative thread reports, subtract the preceding verified sample from the current one within the same thread. Concile stores the total difference in `turn_tokens`. When the component totals reconcile, `turn_usage` also holds the input and output differences. Cached input is a subset of input. Subtract it once to get uncached input. Reasoning is already part of output. The response tooltip shows this split where available. Old events can lack the breakdown. The costs table marks missing data with a dash and partial sums as lower bounds.

For an investigation, match turn boundaries to the provider's usage samples and compare the sum of the individual call totals with the thread delta. Count intermediate tool calls as well as user-visible answers. Report the baseline window, the current window and the gross delta separately. Cache hits alone do not establish a monetary price. Use the provider's cost data when available.
