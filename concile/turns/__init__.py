"""Turn execution building blocks (plan Welle 4).

* `seat_items`: storage model of a seat-run (small status part in `runs.seat_states_json`, streamed items
  in the `seat_items` table of migration 005) and its SQL helpers.
* `coalescer`: `SeatCoalescer`, the single owner of live seat state: batches streaming partials per
  (run, seat item), flushes status transitions and error checkpoints immediately.
* `plan`: the pure round planner of `send_message` (`route_send`, `plan_round`, `plan_timeouts`): targets,
  pre-dispatch side paths, writer serialization, workflow verifier, Autopilot start/continue; no I/O.
"""
