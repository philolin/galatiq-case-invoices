"""Which of the five steps stopped an invoice, as the results page shows it."""

from decimal import Decimal

from invoice_agents.domain import Decision, Flag, FlagCode, Invoice, Outcome, Verdict
from invoice_agents.orchestrator import RunResult
from invoice_agents.progress import Progress, Step, StepState, progress

INV = Invoice(vendor_name="Widgets Inc.", invoice_number="INV-1", total=Decimal("500"))
FULL = ["ingest", "extract", "validate", "approve", "pay", "decision"]


def result(outcome: Outcome, **kw) -> RunResult:
    return RunResult(trace_id="t", file="a.json", outcome=outcome, invoice=kw.pop("invoice", INV), **kw)


def test_a_paid_invoice_finished_every_step():
    p = progress(
        result(Outcome.PAID, decisions=[Decision(actor="policy:auto-approve", verdict=Verdict.APPROVE, rationale="")]),
        FULL,
    )
    assert p.stopped_at is None and all(p.state(s) is StepState.DONE for s in Step)


def test_a_check_that_holds_or_rejects_stops_it_at_validate():
    gate = [Decision(actor="policy:gate", verdict=Verdict.NEEDS_HUMAN, rationale="")]
    p = progress(
        result(Outcome.HELD, decisions=gate, flags=[Flag(code=FlagCode.QTY_EXCEEDS_STOCK, message="")]), FULL[:4]
    )
    assert p == Progress(Step.VALIDATE)
    assert [p.state(s) for s in Step] == [
        StepState.DONE,
        StepState.DONE,
        StepState.STOPPED,
        StepState.NOT_REACHED,
        StepState.NOT_REACHED,
    ]


def test_an_unreadable_file_stops_at_read():
    r = result(Outcome.HELD, invoice=None, flags=[Flag(code=FlagCode.UNREADABLE_DOCUMENT, message="")])
    assert progress(r, ["ingest"]).stopped_at is Step.READ


def test_an_approver_that_wants_a_person_stops_it_at_approve():
    r = result(Outcome.HELD, decisions=[Decision(actor="vp-llm", verdict=Verdict.NEEDS_HUMAN, rationale="")])
    assert progress(r, FULL[:4]).stopped_at is Step.APPROVE


def test_a_payment_the_bank_guard_refused_stops_it_at_pay():
    r = result(
        Outcome.HELD,
        decisions=[
            Decision(actor="vp-rules", verdict=Verdict.APPROVE, rationale=""),
            Decision(actor="payment:idempotency", verdict=Verdict.NEEDS_HUMAN, rationale=""),
        ],
    )
    assert progress(r, FULL).stopped_at is Step.PAY


def test_an_internal_error_stops_it_at_the_step_after_the_last_one_logged():
    assert progress(result(Outcome.HELD, error="boom"), ["ingest", "extract"]).stopped_at is Step.VALIDATE
    assert progress(result(Outcome.HELD, error="boom", invoice=None), []).stopped_at is Step.READ
