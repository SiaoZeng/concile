"""`WorkflowEngine`: durable group workflows, the independent verifier gate and confirmed provider handovers.

Implements Spec v2 P2-E2 & D4 (Plan Slice E.2) in pure Python 3.9+ stdlib as one composition of the package's
parts (map in `concile/workflow/__init__.py`): persistence and status transitions (`store.WorkflowStore`), the
verifier gate (`verifier.WorkflowVerifier`), step execution and `drive` (`runner.WorkflowRunner`) and the confirmed
handover (`handover.WorkflowHandover`). Kind-specific declarations (default steps, verifier policy, handover rules,
preambles) come from the `kinds` registry. The orchestrator wires one engine per data dir.
"""

from __future__ import annotations

from concile.workflow.handover import WorkflowHandover
from concile.workflow.runner import WorkflowRunner


class WorkflowEngine(WorkflowRunner, WorkflowHandover):
    """Durable engine for structured Concile group workflows, independent verification, and handovers."""
