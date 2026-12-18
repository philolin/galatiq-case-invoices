"""Orchestrator: runs one invoice through ingest -> extract -> validate -> gate -> approve -> pay,
writing an audit event at every stage. Any failure ends in the human review queue, never a crash."""

from __future__ import annotations

import contextlib
import hashlib
import traceback
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from pydantic import BaseModel, Field, computed_field
from typing_extensions import TypedDict  # pydantic needs this TypedDict below Python 3.12

from . import agents
from . import normalize as norm
from .domain import (
    OWNER,
    RETRYABLE,
    VERDICT_OUTCOME,
    Decision,
    Flag,
    FlagCode,
    Invoice,
    Outcome,
    Severity,
    Team,
    Tier,
    Verdict,
    deciding,
    gate,
    money,
    read_field_by_field,
    tier_for,
)
from .ingest import Document, UnreadableDocument, parse, read_document
from .llm import LLM, CassetteMiss, LLMError, StructuredOutputError
from .payment import PaymentNotConfirmed, PaymentRefused, PaymentResult, pay, settle_pending
from .store import Ledger, Reference, VendorMatch
from .validation import due_date_missing, lines_signature, validate


class Step(BaseModel):
    who: str = Field(description="The team that does it, or 'No one'")
    what: str


class PaymentRecord(TypedDict):
    """The bank transfer behind a paid result, as stored in the audit trail and shown on the results page."""

    status: str
    idempotency_key: str
    transfer_id: str
    amount: str
    currency: str
    payee: str
    first_trace_id: str


class RunResult(BaseModel):
    trace_id: str
    file: str
    kind: str | None = None
    invoice: Invoice | None = None
    flags: list[Flag] = []
    vendor_id: str | None = None
    vendor_master_name: str | None = None
    tier: Tier | None = None
    outcome: Outcome
    reasons: list[str] = Field(
        default_factory=list, description="Why, in plain English: the findings that decided the outcome"
    )
    also_found: list[str] = Field(
        default_factory=list, description="Other problems found on a rejected invoice; they did not decide it"
    )
    next_steps: list[Step] = Field(default_factory=list, description="What a person does now, and who")
    decisions: list[Decision] = []
    payment: PaymentRecord | None = None
    confidence: float | None = None
    llm: str = "off"
    notes: list[str] = []
    error: str | None = None
    suggestion: agents.Suggestion | None = Field(
        default=None, description="For a held invoice, the AI advisor's suggestion to the person who resolves it"
    )
    decided_earlier: bool = Field(
        default=False,
        description="These exact bytes under this file name were decided by an earlier run; nothing was redone",
    )

    @computed_field  # type: ignore[prop-decorator]  # the decorator order pydantic documents; mypy cannot see it
    @property
    def reason(self) -> str:
        return _sentences(self.reasons) + (" Also: " + _sentences(self.also_found) if self.also_found else "")


@dataclass
class Pipeline:
    ref: Reference
    ledger: Ledger
    llm: LLM | None = None
    notes: list[str] = field(default_factory=list)
    today: date = field(default_factory=date.today)
    advise: bool = False  # ask the AI advisor how a person might resolve each held invoice (needs an LLM)

    def decide(self, paths: list[Path]) -> Iterator[RunResult]:
        """Decide every file, holding the ledger for the whole batch. Payments an earlier run left unconfirmed are
        settled with the bank first, so every check sees only money that moved or may still move. Invoices are grouped
        by vendor and invoice number first, so an original whose revision is in the same batch is held with it instead
        of being paid before the revision is read."""
        superseded = superseded_in_batch(paths)
        with self.ledger.exclusive():
            settle_pending(self.ledger)
            for p in paths:
                yield from self.run_file(p, superseded)

    def run_batch(self, paths: list[Path]) -> list[RunResult]:
        return list(self.decide(paths))

    def run(self, path: Path) -> RunResult:
        """Decide a file that holds one invoice. A file with several gives several results: use run_batch."""
        (result,) = self.run_batch([path])
        return result

    def run_file(self, path: Path, superseded: dict[str, str] | None = None) -> list[RunResult]:
        """Decide every invoice in one file. Running the same file again (same name, same bytes) returns the earlier
        decisions and redoes nothing, so a second batch run converges on the first one's ledger and pays nothing new.
        superseded maps an invoice (by unit name) to the file of its revision in the same batch."""
        try:
            data = path.read_bytes()
            sha256 = hashlib.sha256(data).hexdigest()
            self.ledger.keep_document(sha256, path.name, data)
        except OSError:
            sha256 = None  # unreadable: decided below like any other file, so it is held and the batch goes on
        try:
            doc = read_document(path)
            invoices: Sequence[Invoice | None] = parse(doc)
            problem: Exception | None = None
        except UnreadableDocument as e:
            doc, invoices, problem = None, [None], e
        except Exception as e:  # a parser bug: contained like any other internal error
            doc, invoices, problem = None, [None], e
        results = []
        for i, inv in enumerate(invoices, 1):
            unit = path.name if len(invoices) == 1 else f"{path.name}#{i}"
            unit_sha = (
                sha256 if len(invoices) == 1 or sha256 is None else hashlib.sha256(f"{sha256}#{i}".encode()).hexdigest()
            )
            results.append(self._run_unit(unit, unit_sha, doc, inv, problem, (superseded or {}).get(unit)))
        return results

    def _run_unit(
        self,
        unit: str,
        sha256: str | None,
        doc: Document | None,
        inv: Invoice | None,
        problem: Exception | None,
        superseded_by: str | None = None,
    ) -> RunResult:
        earlier = self.ledger.decided(unit, sha256) if sha256 else None
        if earlier is not None:
            self.ledger.audit(
                earlier["trace_id"], "rerun", "orchestrator", "already decided", {"file": unit, "sha256": sha256}
            )
            return RunResult.model_validate_json(earlier["result_json"]).model_copy(update={"decided_earlier": True})
        trace_id = uuid.uuid4().hex[:12]
        self.notes = []

        def audit(stage, actor, verdict, evidence):
            return self.ledger.audit(trace_id, stage, actor, verdict, evidence)

        self.ledger.start_run(trace_id, unit, sha256)
        try:
            if problem is not None and not isinstance(problem, UnreadableDocument):
                raise problem
            result = self._run(trace_id, unit, sha256, doc, inv, problem, audit, superseded_by)
        except Exception as e:  # last line of defense: one bad invoice never stops a batch
            self._safe_audit(
                audit, "error", "orchestrator", "exception", {"error": repr(e), "traceback": traceback.format_exc()}
            )
            sent = self.ledger.payment_for_trace(trace_id)
            paid_note = (
                f"A payment of {sent['amount']} {sent['currency']} ({sent['status']}, transfer "
                f"{sent['confirmation']}) was already made for this run; verify it before acting."
                if sent
                else "Nothing was paid."
            )
            result = RunResult(
                trace_id=trace_id,
                file=unit,
                outcome=Outcome.HELD,
                error=repr(e),
                reasons=[
                    f"The system hit an internal error ({type(e).__name__}) while processing this file. {paid_note}"
                ],
                next_steps=[Step(who=Team.AP, what="Process this invoice by hand and report the error to IT.")],
            )
        if self.advise and self.llm and result.outcome is Outcome.HELD and doc and result.invoice and not result.error:
            result.suggestion = self._advise(self.llm, result, doc.text, audit)
        result.notes = self.notes
        self._finish(result, audit)
        return result

    def _advise(self, llm: LLM, r: RunResult, text: str, audit) -> agents.Suggestion | None:
        """The outcome is already final. The advisor's answer is only shown to the person and audited."""
        assert r.invoice is not None, "only a read invoice is advised on"
        brief = {
            "invoice": r.invoice.model_dump(mode="json", exclude={"confidence", "unparsed", "corrections"}),
            "tier": r.tier,
            "held_because": [
                {"check": f.code.value, "finding": f.message, "action": f.action}
                for f in r.flags
                if f.severity in (Severity.REVIEW, Severity.BLOCK)
            ],
            "notes": [f.message for f in r.flags if f.severity not in (Severity.REVIEW, Severity.BLOCK)],
        }
        try:
            s = agents.run_advisor(llm, brief, text, self.ref, self.ledger, r.trace_id)
        except Exception as e:  # the suggestion is optional; a failure here must never touch the decision
            self.notes.append(f"No AI suggestion: the advisor failed ({type(e).__name__}).")
            self._safe_audit(audit, "advise", "ai-advisor", "failed", {"error": repr(e)})
            return None
        self._safe_audit(
            audit, "advise", f"ai-advisor:{s.by}", f"suggests {s.action}", {"suggestion_only": True, **s.model_dump()}
        )
        return s

    @staticmethod
    def _safe_audit(audit, *args) -> None:
        # the error path must not raise; the run row and review queue still record the failure
        with contextlib.suppress(Exception):
            audit(*args)

    def _run(
        self,
        trace_id: str,
        unit: str,
        sha256: str | None,
        doc: Document | None,
        inv: Invoice | None,
        problem: UnreadableDocument | None,
        audit,
        superseded_by: str | None = None,
    ) -> RunResult:
        llm_label = self.llm.label if self.llm else "off"
        if problem is not None:
            flag = Flag(
                code=FlagCode.UNREADABLE_DOCUMENT,
                field="document",
                message=f"The file could not be read ({problem})",
                action="Open the original file and enter the invoice by hand, or ask the vendor to send it again.",
            )
            audit("ingest", "reader", "unreadable", {"error": str(problem)})
            r = RunResult(
                trace_id=trace_id, file=unit, flags=[flag], outcome=Outcome.HELD, llm=llm_label, confidence=0.0
            )
            r.reasons, r.also_found, r.next_steps = explain(r)
            return r
        assert doc is not None and inv is not None, "a file that read has its document and invoice"
        audit(
            "ingest",
            "reader",
            "read",
            {"kind": doc.kind, "sha256": doc.sha256, "chars": len(doc.text), "part": inv.part},
        )
        audit("extract", f"parser:{doc.kind}", "parsed", {"invoice": inv.model_dump(mode="json")})
        llm_flags: list[Flag] = []
        gaps = reading_gaps(inv) + (agents.misplaced(inv, doc.text) if self.llm is not None else [])
        if self.llm is not None and inv.part is None and gaps:
            audit("extract", "orchestrator", "ask llm", {"gaps": gaps})
            inv, llm_flags = self._llm_extract(self.llm, inv, doc.text, audit)

        if (
            self.ref.unavailable
        ):  # nothing can be checked against inventory or the vendor master: hold, and decide again next run
            flag = Flag(
                code=FlagCode.INVENTORY_UNAVAILABLE,
                field="inventory",
                message=(
                    f"The inventory and vendor records could not be read ({self.ref.unavailable}), so "
                    "nothing was checked and nothing was paid"
                ),
                action=(
                    "Nothing for now: the next run checks this invoice again. If it stays held, make "
                    "inventory.db readable."
                ),
            )
            audit(
                "validate",
                "reference",
                "unavailable",
                {"flags": [flag.model_dump(mode="json")], "reason": self.ref.unavailable},
            )
            r = RunResult(
                trace_id=trace_id,
                file=unit,
                kind=doc.kind,
                invoice=inv,
                flags=[flag],
                tier=tier_for(inv.total),
                outcome=Outcome.HELD,
                llm=llm_label,
            )
            r.reasons, r.also_found, r.next_steps = explain(r)
            return r
        val = validate(inv, doc.text, self.ref, self.ledger, trace_id, sha256, self.today)
        inv = val.invoice
        flags = val.flags + llm_flags
        if superseded_by:
            flags.append(
                Flag(
                    code=FlagCode.SUPERSEDED_BY_REVISION,
                    field="invoice_number",
                    message=(
                        f"A revised version of {inv.invoice_number}, {superseded_by}, is in the same batch, "
                        "so this earlier version is not paid"
                    ),
                    action=(
                        f"Confirm with whoever placed the order which version stands, then pay that one only "
                        f"({superseded_by} or this file)."
                    ),
                    evidence={"revision_file": superseded_by},
                )
            )
        tier = tier_for(inv.total)
        audit(
            "validate",
            "validator",
            f"{len(flags)} flags",
            {
                "flags": [f.model_dump(mode="json") for f in flags],
                "vendor": val.vendor.__dict__,
                "computed_subtotal": str(val.computed_subtotal),
                "confidence": val.confidence,
                "tier": tier,
            },
        )
        result = RunResult(
            trace_id=trace_id,
            file=unit,
            kind=doc.kind,
            invoice=inv,
            flags=flags,
            tier=tier,
            vendor_id=val.vendor.vendor_id,
            vendor_master_name=val.vendor.name,
            confidence=val.confidence,
            llm=llm_label,
            outcome=Outcome.HELD,
        )

        sent = self.ledger.sent_payment(unit, sha256)
        if (
            sent is not None
        ):  # an earlier attempt was approved and the money moved; it cannot be unsent, so this is paid
            result.payment = {
                "status": "sent",
                "idempotency_key": sent["idempotency_key"],
                "transfer_id": sent["confirmation"],
                "amount": sent["amount"],
                "currency": sent["currency"],
                "payee": val.vendor.name or inv.vendor_name or "",
                "first_trace_id": sent["trace_id"],
            }
            result.decisions = [
                Decision(
                    actor="payment:earlier-attempt",
                    verdict=Verdict.APPROVE,
                    rationale=f"An earlier attempt at this file was approved and paid (transfer "
                    f"{sent['confirmation']}) but stopped "
                    "before recording its decision. Nothing more was sent.",
                )
            ]
            result.outcome = Outcome.PAID
            audit("pay", "payment", "sent earlier", result.payment)
            result.reasons, result.also_found, result.next_steps = explain(result)
            return result

        field_by_field = read_field_by_field(unit, doc.kind)
        gated = gate(flags, field_by_field)
        if gated is not None:
            rule = Decision(
                actor="policy:gate",
                verdict=Verdict.REJECT if gated is Outcome.REJECTED else Verdict.NEEDS_HUMAN,
                rationale=_gate_reason(flags, field_by_field, gated),
            )
            result.decisions = [rule]
            audit(
                "approve",
                "policy:gate",
                gated.value,
                {"blocking": [f.code for f in flags if f.severity in (Severity.BLOCK, Severity.REVIEW)]},
            )
            result.outcome = gated
        else:
            assert tier is not None, "no check holds an invoice without a readable total"
            verdict = self._approve(result, inv, flags, tier, unit, trace_id, audit, doc.text)
            result.outcome = VERDICT_OUTCOME[verdict]

        if result.outcome is Outcome.PAID:
            self.ledger.describe_run(
                trace_id, **_match_columns(result)
            )  # before the bank: a crash after it must still be comparable
            self._pay(result, inv, val.vendor, trace_id, unit, sha256, audit)
        result.reasons, result.also_found, result.next_steps = explain(result)
        return result

    def _llm_extract(self, llm: LLM, det: Invoice, text: str, audit) -> tuple[Invoice, list[Flag]]:
        try:
            llm_inv, retries = agents.llm_extract(llm, text)
        except CassetteMiss as e:
            self.notes.append(
                "LLM extraction skipped: no recorded response for this document (deterministic parse used)."
            )
            audit("extract", "llm", "skipped", {"reason": "cassette miss", "key": str(e)})
            return det, []
        except (StructuredOutputError, LLMError) as e:
            self.notes.append(f"LLM extraction failed ({type(e).__name__}); deterministic parse used.")
            audit("extract", "llm", "failed", {"error": repr(e)})
            return det, []
        merged, disagreements, ungrounded = agents.reconcile(det, llm_inv, text)
        audit(
            "extract",
            llm.label,
            "reconciled",
            {
                "invoice": merged.model_dump(mode="json"),
                "llm_invoice": llm_inv.model_dump(mode="json"),
                "disagreements": disagreements,
                "ungrounded": [f.evidence for f in ungrounded],
                "schema_retries": retries,
            },
        )
        if disagreements:
            self.notes.append(f"Parser and LLM disagree on: {', '.join(disagreements)}.")
        return merged, ungrounded

    def _approve(
        self,
        result: RunResult,
        inv: Invoice,
        flags: list[Flag],
        tier: Tier,
        file: str,
        trace_id: str,
        audit,
        text: str,
    ) -> Verdict:
        if tier is Tier.AUTO:
            d = Decision(
                actor="policy:auto-approve",
                verdict=Verdict.APPROVE,
                rationale=(
                    f"Total {money(inv.total, inv.currency)} is under the $5,000 auto-approval limit and "
                    "no checks failed."
                ),
            )
            result.decisions = [d]
            audit("approve", d.actor, d.verdict, {"rationale": d.rationale})
            return d.verdict
        ctx = agents.ApprovalContext(inv, flags, tier, file, self.ref, self.ledger, trace_id, text)

        def record(decision: Decision, evidence: dict) -> None:
            result.decisions.append(decision)
            audit(
                "approve" if "critic" not in decision.actor else "critique",
                decision.actor,
                decision.verdict,
                {"rationale": decision.rationale, "changed_from": decision.changed_from, **evidence},
            )

        if self.llm is None:
            d = agents.rules_approver(ctx)
            record(d, {})
            return d.verdict
        try:
            decisions, verdict = agents.approval_loop(self.llm, ctx, record)
            if verdict is Verdict.REJECT:  # only the rules reject; an AI objection goes to a person with its reasons
                d = Decision(
                    actor="policy:ai-objection",
                    verdict=Verdict.NEEDS_HUMAN,
                    rationale=(
                        f"The AI approver would turn this invoice down: {decisions[-1].rationale} A person decides."
                    ),
                )
                record(d, {})
                return d.verdict
            return verdict
        except (CassetteMiss, StructuredOutputError, LLMError) as e:
            # A replay with no recorded answer is a failure like any other: no approval happened, so a person decides.
            what = "had no recorded answer" if isinstance(e, CassetteMiss) else f"failed ({type(e).__name__})"
            d = Decision(
                actor="policy:llm-failure",
                verdict=Verdict.NEEDS_HUMAN,
                rationale=f"The approval agent {what}; fail safe to a human.",
            )
            record(d, {"error": repr(e)})
            return d.verdict

    def _pay(
        self, result: RunResult, inv: Invoice, vendor: VendorMatch, trace_id: str, unit: str, sha256: str | None, audit
    ) -> None:
        try:
            p: PaymentResult = pay(
                self.ledger,
                trace_id,
                unit,
                sha256,
                vendor.vendor_id,
                vendor.name or inv.vendor_name or "",
                inv.invoice_number,
                inv.total,
                inv.currency,
            )
        except PaymentRefused as e:
            audit("pay", "payment", "refused", {"reason": str(e)})
            result.outcome = Outcome.HELD
            result.decisions.append(Decision(actor="payment:guard", verdict=Verdict.NEEDS_HUMAN, rationale=str(e)))
            return
        except PaymentNotConfirmed as e:
            audit("pay", "payment", "unconfirmed", {"reason": str(e), "idempotency_key": e.key})
            result.outcome = Outcome.HELD
            result.flags.append(
                Flag(
                    code=FlagCode.PAYMENT_NOT_CONFIRMED,
                    field="payment",
                    evidence={"idempotency_key": e.key, "why": str(e)},
                    message=(
                        f"The bank has not confirmed the payment of {money(inv.total, inv.currency)} ({e}). "
                        "Nothing more will be sent for it until the next run, which retries with the same "
                        "idempotency key, "
                        "so the bank returns the original transfer if one went through and it can never be paid twice"
                    ),
                    action=(
                        f"Nothing for now: the next run retries it. If it stays held, ask the bank whether "
                        f"key {e.key} executed."
                    ),
                )
            )
            result.decisions.append(Decision(actor="payment:bank", verdict=Verdict.NEEDS_HUMAN, rationale=str(e)))
            return
        result.payment = {
            "status": p.status,
            "idempotency_key": p.idempotency_key,
            "transfer_id": p.transfer_id,
            "amount": str(p.amount),
            "currency": p.currency,
            "payee": p.payee,
            "first_trace_id": p.first_trace_id,
        }
        audit("pay", "payment", p.status, result.payment)
        if p.status == "already_paid":
            result.outcome = Outcome.HELD
            result.decisions.append(
                Decision(
                    actor="payment:idempotency",
                    verdict=Verdict.NEEDS_HUMAN,
                    rationale=(
                        f"Idempotency key already used by trace {p.first_trace_id} (transfer "
                        f"{p.transfer_id}); no second payment made."
                    ),
                )
            )

    def _finish(self, r: RunResult, audit) -> None:
        inv = r.invoice
        self._safe_audit(
            audit,
            "decision",
            "orchestrator",
            r.outcome.value,
            {
                "tier": r.tier,
                "reason": r.reason,
                "next_steps": [s.model_dump() for s in r.next_steps],
                "flags": [f.code for f in r.flags],
                "decisions": [d.model_dump(mode="json") for d in r.decisions],
                "payment": r.payment,
            },
        )
        self.ledger.finish_run(
            r.trace_id,
            **_match_columns(r),
            tier=r.tier.value if r.tier else None,
            outcome=r.outcome.value,
            reason=r.reason,
            confidence=r.confidence,
            result_json=r.model_dump_json(),
            retryable=any(f.code in RETRYABLE for f in r.flags),
        )
        self.ledger.close_retried(r.trace_id, r.file)
        if r.outcome is Outcome.HELD:
            review_flags = [f for f in r.flags if f.severity in (Severity.REVIEW, Severity.BLOCK)] or r.flags
            self.ledger.enqueue_review(
                r.trace_id,
                file=r.file,
                invoice_number=inv.invoice_number if inv else None,
                vendor_name=inv.vendor_name if inv else None,
                total=str(inv.total) if inv and inv.total is not None else None,
                currency=inv.currency if inv else None,
                confidence=r.confidence,
                reasons_json=_json(
                    [f.message for f in review_flags] or [d.rationale for d in r.decisions[-1:]] or [r.reason]
                ),
                flagged_fields_json=_json(sorted({f.field for f in review_flags if f.field})),
            )


def _match_columns(r: RunResult) -> dict:
    """What duplicate, repeat and split checks compare a later invoice against."""
    inv = r.invoice
    return {
        "invoice_number": inv.invoice_number if inv else None,
        "vendor_key": r.vendor_id or norm.vendor_key(inv.vendor_name if inv else None),
        "vendor_name": inv.vendor_name if inv else None,
        "invoice_date": str(inv.invoice_date) if inv and inv.invoice_date else None,
        "total": str(inv.total) if inv and inv.total is not None else None,
        "currency": inv.currency if inv else None,
        "lines_sig": lines_signature(inv) if inv else None,
    }


def _json(v) -> str:
    import json

    return json.dumps(v)


def _gate_reason(flags: list[Flag], field_by_field: bool, outcome: Outcome) -> str:
    if outcome is Outcome.REJECTED:
        action, decided = "Rejected by rule", deciding(flags, field_by_field, outcome)
    else:
        action, decided = "Held for a person by rule", [f for f in flags if f.severity is Severity.REVIEW]
    codes = sorted({f.code.value for f in decided})
    return (
        f"{action}: {', '.join(codes)}. The approval agent is not consulted when data is unclear or a hard check fails."
    )


ATTACK_FLAGS = {FlagCode.PROMPT_INJECTION, FlagCode.FRAUD_SIGNALS}


def explain(r: RunResult) -> tuple[list[str], list[str], list[Step]]:
    """Why the invoice ended where it did, in plain English, and what a person does next and who.
    Built from the checks that decided the outcome; vendor and amount are shown alongside, not repeated here."""
    last = r.decisions[-1] if r.decisions else None
    if r.outcome is Outcome.PAID:
        assert r.invoice is not None and last is not None, "a paid result has its invoice and its approval"
        payee = (r.vendor_master_name or r.invoice.vendor_name or "").rstrip(".")
        if last.actor == "payment:earlier-attempt":
            paid_why = last.rationale
        elif last.actor == "policy:auto-approve":
            paid_why = "Every check passed and the amount is under $5,000, so it was approved automatically."
        else:
            assert r.tier is not None, "a paid result above the auto-approval limit has its tier"
            limits = "$5,000 to $25,000" if r.tier is Tier.VP else "over $25,000"
            if last.actor.endswith("-rules"):
                paid_why = (
                    f"Every check passed. Amounts of {limits} need {r.tier.value.upper()} sign-off; in this demo "
                    "that sign-off "
                    "is automatic for an invoice that passes every check, and no person reviewed it."
                )
            else:
                paid_why = (
                    f"Every check passed. Amounts of {limits} need {r.tier.value.upper()} sign-off, and the AI "
                    f"reviewer standing in for the {r.tier.value.upper()} approved it."
                )
        return [paid_why], [], [Step(who="No one", what=f"Nothing to do. The money was sent to {payee}.")]
    decisive = deciding(r.flags, read_field_by_field(r.file, r.kind), r.outcome)
    # Text aimed at the approver, or the tactics of invoice fraud, is looked at first: its message (which quotes the
    # text) leads the reason and Security's step leads the steps, whatever else is wrong with the invoice.
    attack = [f for f in r.flags if f.code in ATTACK_FLAGS]
    rest = [f for f in decisive if f not in attack]
    why = [f.message.rstrip(".") + "." for f in attack + rest] or ([last.rationale] if last else [])
    if r.outcome is Outcome.REJECTED:
        also = [
            f.message.rstrip(".") + "."
            for f in r.flags
            if f.severity is Severity.REVIEW and f not in attack and f not in decisive
        ]
        fraud = [f for f in r.flags if f.code is FlagCode.FRAUD_SIGNALS]
        # Possible fraud: the sender is not to be contacted through the invoice, so the vendor-facing steps are dropped.
        acting = fraud or attack + [f for f in r.flags if f.code is FlagCode.MISSING_VENDOR and f not in attack] + rest
        return why, also, _steps(acting) or [Step(who=Team.AP, what="Send the vendor the reason above.")]
    return (
        why,
        [],
        _steps(attack + rest) or [Step(who=Team.AP, what="Read the approver's notes and decide whether to pay.")],
    )


def _steps(flags: list[Flag]) -> list[Step]:
    seen = dict.fromkeys((OWNER.get(f.code, Team.AP), f.action) for f in flags if f.action)
    # A suspected impersonation or fraud is checked before anyone works on the rest of the invoice.
    return [Step(who=who, what=what) for who, what in sorted(seen, key=lambda s: s[0] is not Team.SECURITY)]


def _sentences(parts: list[str]) -> str:
    return " ".join(p.rstrip(".") + "." for p in parts)


def reading_gaps(inv: Invoice) -> list[str]:
    """Fields the rules reader left empty that a decision needs. The LLM is asked only when this is not empty,
    so a document the rules read completely costs no call and keeps its rules reading."""
    needed = ("vendor_name", "invoice_number", "invoice_date", "total")
    gaps = [f for f in needed if getattr(inv, f) is None and f not in inv.unparsed]
    if not inv.line_items:
        gaps.append("line_items")
    if due_date_missing(inv):  # MISSING_DUE_DATE would hold the invoice
        gaps.append("due_date")
    return gaps


def superseded_in_batch(paths: list[Path]) -> dict[str, str]:
    """Earlier versions of an invoice whose revision is in the same batch, by unit name (as run_file names them),
    mapped to the revision's unit name. Versions are grouped by vendor and invoice number; identical copies are not
    versions (the duplicate check rejects them). The version with the highest revision label stands; files that
    cannot be read are left to the pipeline."""
    groups: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
    for p in paths:
        try:
            doc = read_document(p)
            invoices = parse(doc)
        except Exception:
            continue
        for i, inv in enumerate(invoices, 1):
            unit = p.name if len(invoices) == 1 else f"{p.name}#{i}"
            if inv is not None and inv.invoice_number and inv.vendor_name:
                key = doc.sha256 if len(invoices) == 1 else f"{doc.sha256}#{i}"
                groups.setdefault((norm.vendor_key(inv.vendor_name), inv.invoice_number), []).append(
                    (inv.revision or "", key, unit)
                )
    out = {}
    for versions in groups.values():
        latest = max(versions, key=lambda v: v[0])
        if not latest[0]:
            continue  # no revision label: two different documents under one number are the duplicate check's to judge
        for rev, sha, unit in versions:
            if rev < latest[0] and sha != latest[1]:
                out[unit] = latest[2]
    return out


def collect(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(
            p for p in path.iterdir() if p.is_file() and not p.name.startswith(".")
        )  # every file gets a decision, whatever its extension
    return [path]
