"""Pure policy for a work candidate or a final quorum, mirrored in WorkGate.lean."""
from dataclasses import dataclass


@dataclass(frozen=True)
class WorkGate:
    stopped: bool = False
    hard_block: bool = False
    fresh: bool = False
    allowed: bool = False
    ready: bool = False
    request: bool = False
    job: bool = False
    approval: bool = False
    inflight: bool = False
    quorum: bool = False

    def choose(self) -> str:
        """Stop, resolve, dispatch, wait, or finish. A ready candidate can be independent."""
        if self.stopped:
            return "S"
        if self.hard_block or (self.fresh and not self.allowed):
            return "R"
        if self.fresh:
            return "D" if self.ready else "W"
        if self.request or self.job or self.approval or self.inflight:
            return "W"
        return "F" if self.quorum else "R"
