"""Durable multi-step group workflows (plan task 5B, P2-8).

* `kinds`: the declarative `WorkflowKind` registry (preamble, default steps, verifier policy, handover rules).
* `store`: persistence of the `workflows` table, status transitions (`ledger_common`), CRUD, export, rollback flag.
* `runner`: step execution, resume, remediation and the run-bound `drive` loop.
* `verifier`: the independent verifier gate (evidence audit, verifier budget, Hard D4 invariant).
* `handover`: the confirmed provider handover (`handover_confirm` interaction, authorized bundle).
* `engine`: `WorkflowEngine`, the composition the orchestrator wires.

The package initializer imports nothing: the low-level slash registry imports `kinds` without the DB layer.
"""
