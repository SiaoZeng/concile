"""Measure changed compact state polls with synthetic rooms. Run as python -m scripts.bench_sidebar."""
from pathlib import Path
from statistics import median
from typing import Any, Dict

from scripts import bench


def measure(count: int) -> None:
    with bench._scenario_dir("sidebar") as tmp, bench.isolated_env(Path(tmp)):
        rig = bench.Rig(Path(tmp), bench.SEATS_4)
        try:
            for index in range(1, count):
                rig.log.create_room(title=f"Room {index}", workspace_path=str(rig.workspace),
                                    seat_configs=rig.room["seat_configs"])
            state: Dict[str, Any] = {}
            rig.turn()
            boot, _, _ = rig.rpc("concile_app_state", bench._ui_poll_args(rig, state))
            bench._absorb(state, boot)
            times = []
            sizes = []
            # Keep the cursor and known hashes between calls, just like the UI.
            for index in range(44):
                rig.log.append_event(rig.room_id, author_seat="user", kind="question",
                                     content=f"A test message {index}")
                out, size, elapsed = rig.rpc("concile_app_state", bench._ui_poll_args(rig, state))
                if out.get("unchanged") or not out.get("events") or len(out.get("rooms", [])) != count:
                    raise RuntimeError("Expected one changed poll with the complete sidebar")
                bench._absorb(state, out)
                if index >= 4:
                    times.append(elapsed * 1000)
                    sizes.append(size)
            print(f"{count:5} {median(times):9.3f} {median(sizes):12.0f}")
        finally:
            rig.close()


if __name__ == "__main__":
    print("rooms median_ms median_bytes")
    for room_count in (1, 20, 80):
        measure(room_count)
