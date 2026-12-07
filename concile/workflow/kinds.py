"""The declarative registry of workflow kinds: one `WorkflowKind` per durable group workflow.

A kind declares its preamble (the i18n key `workflow.preamble.<name>`, EN/DE/zh-TW in `concile.i18n`), its default
builder steps, its verifier policy and its handover rules. The slash commands of the kinds (`concile/slash/workflow.py`,
`/review` in `concile/slash/turn.py`) take their prompt `mandate` from here, the English preamble: provider prompts
stay English whatever the room locale, so the localized texts serve the user-facing surfaces (`preamble(locale)`).
`store.start_workflow` builds the steps, `verifier` and `runner` read the verifier policy, `handover` the handover
rules, and the turn engine (`turns/plan.py`, `services/turns.py`) the default objective and the native-command rules.
Side-effect free (no DB, no clock): the low-level slash registry imports it.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, Mapping, Optional, Tuple

from concile.i18n import DEFAULT_LOCALE, t


@dataclass(frozen=True)
class StepTemplate:
    """One default step of a kind (`name` is the step key in `artifacts.step_outputs`)."""

    name: str
    title: str
    role: str = "builder"


@dataclass(frozen=True)
class VerifierPolicy:
    """How the independent verifier gate of a kind runs.

    * `default_budget`: the verifier budget when the caller names none (`store.start_workflow`).
    * `remediation_title`: the title of the builder step appended after a rejection (`runner.add_remediation_step`).
    """

    default_budget: Mapping[str, Any]
    remediation_title: str


@dataclass(frozen=True)
class HandoverRules:
    """How a confirmed provider handover of a kind is requested (`handover.create_handover_interaction`).

    * `ttl_seconds`: lifetime of the `handover_confirm` interaction when the caller names none.
    """

    ttl_seconds: float


DEFAULT_VERIFIER = VerifierPolicy(
    default_budget=MappingProxyType({"max_seconds": 300}),
    remediation_title="Address verifier counter-findings with concrete evidence",
)
DEFAULT_HANDOVER = HandoverRules(ttl_seconds=1800.0)


@dataclass(frozen=True)
class WorkflowKind:
    """One workflow kind: its name (the slash command word), preamble key, default steps and policies.

    Kind-specific turn rules (read by `turns/plan.py` and `services/turns.py`, which name no kind themselves):

    * `default_objective`: the objective when the slash command has no argument.
    * `native_command`: a provider `Capabilities` flag. A seat with it runs the kind's own slash command natively as
      the workflow step named like the kind (builder or verifier); a round with exactly one worker plans that single
      native step instead of the default steps.
    * `native_single_step`: a provider `Capabilities` flag. A round whose only target seat has it plans the kind as
      that single native step, and the builder seat's CLI runs the kind's own slash command natively.
    """

    name: str
    steps: Tuple[StepTemplate, ...]
    verifier: VerifierPolicy = DEFAULT_VERIFIER
    handover: HandoverRules = DEFAULT_HANDOVER
    default_objective: str = ""
    native_command: str = ""
    native_single_step: str = ""

    @property
    def preamble_key(self) -> str:
        return f"workflow.preamble.{self.name}"

    def preamble(self, locale: Optional[str]) -> str:
        """The kind's preamble in `locale` (English for an unknown locale)."""
        return t(self.preamble_key, locale or DEFAULT_LOCALE)

    @property
    def mandate(self) -> str:
        """The prompt preamble a seat gets when the kind's slash command runs as a prompt template (English)."""
        return self.preamble(DEFAULT_LOCALE)


# The provider capability flags the native rules name (`concile.providers.base.Capabilities` fields; a test checks).
SLASH_PAYLOAD = "slash_payload"  # the CLI takes the slash command as a structured payload (native `/review`)
NATIVE_SLASH_EXPANSION = "native_slash_expansion"  # the CLI expands its own slash commands found in the prompt


def _steps(*triples: Tuple[str, str]) -> Tuple[StepTemplate, ...]:
    return tuple(StepTemplate(name, title) for name, title in triples)


# Registry order is the order of `WORKFLOW_KINDS` (part of the start-workflow error message).
KINDS: Tuple[WorkflowKind, ...] = (
    WorkflowKind("teamwork", _steps(
        ("plan", "Decompose objective and plan changes"),
        ("implement", "Implement changes with tests and concrete proof"),
        ("summarize", "Assemble evidence package for independent verification"),
    ), native_single_step=NATIVE_SLASH_EXPANSION),
    WorkflowKind("swarm", _steps(
        ("shard", "Partition task across parallel worker slices"),
        ("execute", "Execute worker slices and collect artifacts"),
        ("integrate", "Integrate outputs and collect verification proof"),
    ), native_single_step=NATIVE_SLASH_EXPANSION),
    WorkflowKind("research", _steps(
        ("frame", "Frame research questions and source scope"),
        ("investigate", "Gather primary sources and concrete citations"),
        ("synthesize", "Synthesize findings with falsifiable claims"),
    )),
    WorkflowKind("review", _steps(
        ("inspect", "Inspect diff, invariants, and affected surfaces"),
        ("audit", "Check edge cases, regressions, and test coverage"),
        ("report", "Produce evidence-backed review findings"),
    ), default_objective="uncommitted", native_command=SLASH_PAYLOAD),
    WorkflowKind("brainstorm", _steps(
        ("diverge", "Generate distinct solution frames and alternatives"),
        ("critique", "Stress-test trade-offs and failure modes"),
        ("converge", "Select concrete recommendation with rationale"),
    )),
    WorkflowKind("learn", _steps(
        ("capture", "Capture root cause and concrete correction evidence"),
        ("generalize", "Distill reusable invariant or rule"),
        ("validate", "Verify rule against triggering scenario"),
    ), default_objective="Capture key lessons from this conversation", native_single_step=NATIVE_SLASH_EXPANSION),
    WorkflowKind("alien-science", _steps(
        ("atomize", "Extract reusable mechanism atoms with provenance"),
        ("recombine", "Synthesize cross-domain bridges and hypotheses"),
        ("ground", "Ground proposals with falsification criteria and evidence"),
    )),
)

WORKFLOW_KINDS: Tuple[str, ...] = tuple(k.name for k in KINDS)

_BY_NAME: Dict[str, WorkflowKind] = {}
for _kind in KINDS:
    if _kind.name in _BY_NAME:
        raise RuntimeError(f"workflow kind {_kind.name!r} is declared twice")
    if _kind.mandate == _kind.preamble_key:
        raise RuntimeError(f"workflow kind {_kind.name!r} has no `{_kind.preamble_key}` preamble in concile.i18n")
    _BY_NAME[_kind.name] = _kind


def find(name: str) -> Optional[WorkflowKind]:
    """The kind called `name` (case and surrounding blanks ignored), None for an unknown kind."""
    return _BY_NAME.get(str(name or "").strip().lower())


def get(name: str) -> WorkflowKind:
    """The kind called `name` (case and surrounding blanks ignored); ValueError for an unknown kind."""
    kind = find(name)
    if kind is None:
        raise ValueError(f"Unsupported workflow kind: {name!r} (expected one of {', '.join(WORKFLOW_KINDS)}).")
    return kind
