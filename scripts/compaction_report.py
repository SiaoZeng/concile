"""Report observed automatic compaction attempts by driver and strategy as aggregate JSON."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from concile.providers.drivers import COMPACTION_STRATEGIES, DRIVER_SPECS


@dataclass
class _Counts:
    attempts: int = 0
    confirmed: int = 0
    times: list[int] = field(default_factory=list)

    def observe(self, confirmed: bool, duration: object) -> None:
        self.attempts += 1
        self.confirmed += int(confirmed)
        if type(duration) is int and duration >= 0:
            self.times.append(duration)

    def summary(self, days: int | None) -> dict:
        self.times.sort()

        def percentile(p: int) -> int | None:
            return self.times[(len(self.times) * p - 1) // 100] if self.times else None

        return {
            "attempts": self.attempts, "confirmed": self.confirmed, "unconfirmed": self.attempts - self.confirmed,
            "attempts_per_day": round(self.attempts / days, 4) if days else None,
            "timed": len(self.times), "p50_ms": percentile(50), "p95_ms": percentile(95),
        }


def report(path: Path, *, days: int | None = None, now: float | None = None) -> dict:
    """Read a single SQLite snapshot. Never forward free text, seat names or arbitrary metadata tags."""
    sql = "SELECT metadata_json FROM events WHERE kind = 'system_note'"
    params = ()
    if days is not None:
        if days < 1:
            raise ValueError("days must be positive")
        end = time.time() if now is None else now
        sql += " AND created_at >= ? AND created_at < ?"
        params = (end - days * 86400, end)
    counts = defaultdict(_Counts)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for (raw,) in db.execute(sql, params):
            meta = json.loads(raw)
            if not isinstance(meta, dict) or not isinstance(meta.get("auto_compact"), bool):
                continue
            driver = meta.get("provider")
            strategy = meta.get("compact_strategy")
            if not isinstance(driver, str) or driver not in DRIVER_SPECS:
                driver = "unknown"
            if not isinstance(strategy, str) or strategy not in COMPACTION_STRATEGIES:
                strategy = "unknown"
            counts[driver, strategy].observe(meta["auto_compact"], meta.get("duration_ms"))
    return {"days": days, "groups": [
        {"provider": driver, "strategy": strategy, **group.summary(days)}
        for (driver, strategy), group in sorted(counts.items())
    ]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--days", type=int, help="Trailing 24-hour periods (default: all history)")
    args = parser.parse_args()
    if args.days is not None and args.days < 1:
        parser.error("--days must be positive")
    try:
        result = report(args.database, days=args.days)
    except (sqlite3.Error, ValueError, OverflowError) as exc:
        parser.error(f"Cannot read compaction metrics ({type(exc).__name__})")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
