"""A person's answer to a held invoice: pay it or reject it.

The pipeline never pays a held invoice. This module is the one way a held invoice is finished, and it needs a name and
a reason. Paying goes through the same idempotent `payment.pay` as an automatic payment (same key, same bank, same
rule that settles unconfirmed payments first), so a rerun or a second click never pays twice. The run's own decision
stays "held"; the answer is stored beside it (the `resolutions` table), in the audit trail and in the review queue.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .domain import OWNER, VP_MAX, FlagCode, Outcome, Team, money
from .orchestrator import RunResult
from .payment import PaymentNotConfirmed, PaymentRefused, pay, settle_pending
from .store import Ledger

MAX_TEXT = 500
# The two-person rule, in one place: paying a held invoice needs a second, different person when its total is over
# the brief's CFO tier, or when it was held for a reason Security owns (fraud signs, prompt injection, a look-alike
# vendor, a payee that differs from the master record), whatever the amount. Rejecting always needs one person.
TWO_PERSON_ABOVE = VP_MAX
TWO_PERSON_CODES = frozenset(c for c, team in OWNER.items() if team is Team.SECURITY)


def second_approver_reason(result: RunResult) -> str | None:
    """Why paying this held invoice needs two people, or None when one is enough."""
    total = result.invoice.total if result.invoice else None
    if total is not None and total > TWO_PERSON_ABOVE:
        return f"its total is over {money(TWO_PERSON_ABOVE, 'USD')}"
    if any(f.code in TWO_PERSON_CODES for f in result.flags):
        return "it was held for a security reason"
    return None


def same_person(a: str, b: str) -> bool:
    """Case, spaces and punctuation aside: 'Pat', ' pat ' and 'Pat.' are one person."""
    return "".join(re.findall(r"\w+", a.casefold())) == "".join(re.findall(r"\w+", b.casefold()))


def approvers(result: RunResult, by: str, second: str | None) -> str | None:
    """The cleaned second name for paying `result`, or None if nobody is needed and none was given."""
    reason = second_approver_reason(result)
    if not (second or "").strip():
        if reason:
            raise ResolveRefused(
                f"Paying {result.file} needs a second person to approve it, because {reason}. Add their name."
            )
        return None
    second = clean("the second approver's name", second)
    if same_person(by, second):
        raise ResolveRefused(
            "The second approver must be a different person from the first. Ask someone else to approve it too."
        )
    return second


class Action(StrEnum):
    PAY = "pay"
    REJECT = "reject"


class ResolveRefused(Exception):
    """The invoice cannot be resolved this way. The message says why, for the person who asked."""


class AlreadyResolved(ResolveRefused):
    def __init__(self, message: str, decision: str):
        super().__init__(message)
        self.decision = decision  # paid | rejected | superseded


@dataclass(frozen=True)
class Resolved:
    file: str
    trace_id: str
    decision: str  # paid | rejected
    by: str
    note: str
    amount: str | None = None
    currency: str | None = None
    payee: str | None = None
    transfer_id: str | None = None
    second: str | None = None
    superseded: tuple[str, ...] = ()  # files closed beside it, unpaid

    def summary(self) -> str:
        if self.decision == "paid":
            text = (
                f"Paid {money(self.amount, self.currency)} to {self.payee} for {self.file} "
                f"(transfer {self.transfer_id}), approved by {self.by}"
                + (f" and {self.second}." if self.second else ".")
            )
        else:
            text = f"Rejected {self.file}, decided by {self.by}. Nothing was paid."
        if self.superseded:
            text += f" Closed without payment as replaced by it: {', '.join(self.superseded)}."
        return text


def clean(label: str, value: str | None) -> str:
    text = " ".join((value or "").split())
    if not text:
        raise ResolveRefused(f"Say {label}: it is written in the audit trail beside the decision.")
    if len(text) > MAX_TEXT:
        raise ResolveRefused(f"{label.capitalize()} is too long ({len(text)} characters; at most {MAX_TEXT}).")
    return text


def resolve(
    ledger: Ledger, ref: str, action: Action, by: str | None, note: str | None, second: str | None = None
) -> Resolved:
    """Pay or reject the held invoice `ref` (a file name or a trace id). Raises ResolveRefused, and changes nothing,
    unless it is held, still waiting, and (to pay) not already paid under its vendor and invoice number."""
    by = clean("who you are", by)
    note = clean("why", note)
    with ledger.exclusive():
        settle_pending(ledger)  # money the bank may have moved counts as paid before we look
        run = held_run(ledger, ref)
        if action is Action.REJECT:
            with ledger.transaction():
                ledger.record_resolution(run["trace_id"], "rejected", by, note)
            return Resolved(run["file"], run["trace_id"], "rejected", by, note)
        return _pay(ledger, run, by, note, second)


def held_run(ledger: Ledger, ref: str):
    """The run `ref` names, if a person can still answer it. Raises ResolveRefused (AlreadyResolved) otherwise."""
    run = ledger.run_to_resolve(ref)
    if run is None:
        raise ResolveRefused(f"No invoice or trace id matches {ref!r}.")
    earlier = ledger.resolution(run["trace_id"])
    if earlier is not None:
        raise AlreadyResolved(_already(run["file"], earlier), earlier["decision"])
    if run["outcome"] != Outcome.HELD:
        raise ResolveRefused(f"{run['file']} was {run['outcome']}, not held. Only a held invoice can be resolved.")
    if run["retryable"]:
        raise ResolveRefused(
            f"{run['file']} was held for a fault of ours, not for a person to decide. Run ./run.sh again and it is "
            "decided afresh."
        )
    return run


@dataclass(frozen=True)
class Preview:
    file: str
    amount: str
    payee: str
    reasons: tuple[str, ...]  # the problems that held it: what the person is overriding
    second_needed: bool


def payment_preview(ledger: Ledger, ref: str, by: str | None = None, second: str | None = None) -> Preview:
    """What paying would send, for the confirmation. Refuses like resolve does, names included."""
    result = RunResult.model_validate_json(held_run(ledger, ref)["result_json"])
    inv = result.invoice
    _payable(result)
    assert inv is not None
    approvers(result, clean("who you are", by), second)
    return Preview(
        result.file,
        money(inv.total, inv.currency),
        result.vendor_master_name or inv.vendor_name or "",
        tuple(result.reasons),
        second_approver_reason(result) is not None,
    )


def _payable(result: RunResult) -> None:
    inv = result.invoice
    if inv is None or not result.vendor_id or inv.total is None or inv.total <= 0 or not inv.currency:
        raise ResolveRefused(
            f"{result.file} cannot be paid from here: it has no vendor on the approved list, no invoice number or no "
            "readable total. Reject it, or fix the invoice and send it through again."
        )


def _pay(ledger: Ledger, run, by: str, note: str, second: str | None) -> Resolved:
    result = RunResult.model_validate_json(run["result_json"])
    sha256, file, trace, inv = run["sha256"], result.file, result.trace_id, result.invoice
    _payable(result)
    second = approvers(result, by, second)
    assert inv is not None and inv.total is not None and inv.currency
    payee = result.vendor_master_name or inv.vendor_name or ""
    try:
        paid = pay(ledger, trace, file, sha256, result.vendor_id, payee, inv.invoice_number, inv.total, inv.currency)
    except PaymentRefused as e:
        raise ResolveRefused(f"{file} was not paid: {e}") from e
    except PaymentNotConfirmed as e:
        raise ResolveRefused(
            f"{file} was not paid yet: {e}. Nothing is lost; try again in a moment and the same payment resumes."
        ) from e
    if paid.status == "already_paid":
        raise ResolveRefused(
            f"{inv.invoice_number} from {payee} was already paid ({money(paid.amount, paid.currency)}, transfer "
            f"{paid.transfer_id}), so {file} was not paid again. Reject it if it is a repeat."
        )
    partners = _partners(ledger, result)
    with ledger.transaction():
        ledger.record_resolution(
            trace,
            "paid",
            by,
            note,
            amount=str(paid.amount),
            currency=paid.currency,
            payee=payee,
            transfer_id=paid.transfer_id,
            **({"second_by": second} if second else {}),
        )
        for partner in partners:
            ledger.record_resolution(
                partner["trace_id"],
                "superseded",
                by,
                f"{file} was paid instead. {note}",
                related_trace=trace,
            )
    return Resolved(
        file,
        trace,
        "paid",
        by,
        note,
        str(paid.amount),
        paid.currency,
        payee,
        paid.transfer_id,
        second,
        tuple(p["file"] for p in partners),
    )


def _partners(ledger: Ledger, result: RunResult) -> list:
    """The other version of an original and revision pair, if it is still waiting for a person."""
    linked = {
        FlagCode.SUPERSEDED_BY_REVISION: "revision_file",
        FlagCode.REVISED_INVOICE: "prior_file",
    }
    files = {f.evidence[linked[f.code]] for f in result.flags if f.code in linked and f.evidence.get(linked[f.code])}
    found = []
    for file in sorted(files):
        row = ledger.run_to_resolve(file)
        if (
            row is not None
            and row["file"] == file
            and row["outcome"] == Outcome.HELD
            and not row["retryable"]
            and ledger.resolution(row["trace_id"]) is None
        ):
            found.append(row)
    return found


def _already(file: str, r) -> str:
    when = r["at"][:16].replace("T", " ")
    if r["decision"] == "paid":
        what = f"paid {money(r['amount'], r['currency'])} to {r['payee']} (transfer {r['transfer_id']})"
    elif r["decision"] == "superseded":
        what = "closed without payment because its other version was resolved"
    else:
        what = "rejected"
    return f"{file} was already {what} by {r['by_name']} on {when} UTC: {r['note'].rstrip('.')}. Nothing more was done."
