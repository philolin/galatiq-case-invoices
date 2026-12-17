"""Where an invoice got to: the five steps every invoice goes through, and the one that stopped it.

Worked out from a finished RunResult and the stages its audit trail logged. Nothing here decides anything;
it only says which step the decision happened at, for the results page.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from .domain import FlagCode, Outcome


class Step(StrEnum):
    READ = "read"
    EXTRACT = "extract"
    VALIDATE = "validate"
    APPROVE = "approve"
    PAY = "pay"


class StepState(StrEnum):
    DONE = "done"
    STOPPED = "stopped"
    NOT_REACHED = "not_reached"


STEPS = list(Step)
_STAGE_STEP = {
    "ingest": Step.READ,
    "extract": Step.EXTRACT,
    "validate": Step.VALIDATE,
    "approve": Step.APPROVE,
    "critique": Step.APPROVE,
    "pay": Step.PAY,
}


@dataclass(frozen=True)
class Progress:
    stopped_at: Step | None  # None: every step done, the invoice was paid

    def state(self, step: Step) -> StepState:
        if self.stopped_at is None or STEPS.index(step) < STEPS.index(self.stopped_at):
            return StepState.DONE
        return StepState.STOPPED if step is self.stopped_at else StepState.NOT_REACHED


def progress(result, stages: Iterable[str]) -> Progress:
    """result: an orchestrator.RunResult. stages: the audit-trail stages logged for it, in order."""
    if result.outcome is Outcome.PAID:
        return Progress(None)
    if result.error:  # internal error: it stopped at the step after the last one the trail finished
        reached = [_STAGE_STEP[s] for s in stages if s in _STAGE_STEP]
        return Progress(STEPS[min(STEPS.index(reached[-1]) + 1, len(STEPS) - 1)] if reached else Step.READ)
    if result.invoice is None or any(f.code is FlagCode.UNREADABLE_DOCUMENT for f in result.flags):
        return Progress(Step.READ)
    actors = [d.actor for d in result.decisions]
    if any(a.startswith("payment:") for a in actors):
        return Progress(Step.PAY)
    if "policy:gate" in actors:
        return Progress(Step.VALIDATE)
    return Progress(Step.APPROVE)
