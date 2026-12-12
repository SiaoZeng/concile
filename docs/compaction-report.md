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
