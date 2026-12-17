"""Orchestrator: runs one invoice through ingest -> extract -> validate -> gate -> approve -> pay,
writing an audit event at every stage. Any failure ends in the human review queue, never a crash."""
from __future__ import annotations

import hashlib
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, computed_field

from . import agents, normalize as norm
from .domain import (OWNER, UNCERTAIN_EXTRACTION, VERDICT_OUTCOME, Decision, Flag, FlagCode, Invoice, Outcome, Severity, Team, Tier, Verdict,
                     gate, money, tier_for)
from .ingest import UnreadableDocument, parse, read_document
from .llm import LLM, CassetteMiss, LLMError, StructuredOutputError
from .payment import PaymentRefused, PaymentResult, pay
from .store import Ledger, Reference, VendorMatch
from .validation import lines_signature, validate

SUPPORTED = {".txt", ".pdf", ".json", ".csv", ".xml", ".eml", ".md"}


class Step(BaseModel):
    who: str = Field(description="The team that does it, or 'No one'")
    what: str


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
    reasons: list[str] = Field(default_factory=list, description="Why, in plain English: the findings that decided the outcome")
    also_found: list[str] = Field(default_factory=list, description="Other problems found on a rejected invoice; they did not decide it")
    next_steps: list[Step] = Field(default_factory=list, description="What a person does now, and who")
    decisions: list[Decision] = []
    payment: dict[str, Any] | None = None
    confidence: float | None = None
    llm: str = "off"
    notes: list[str] = []
    error: str | None = None
    decided_earlier: bool = Field(False, description="These exact bytes under this file name were decided by an earlier run; nothing was redone")

    @computed_field
    @property
    def reason(self) -> str:
        return _sentences(self.reasons) + (" Also: " + _sentences(self.also_found) if self.also_found else "")


@dataclass
class Pipeline:
    ref: Reference
    ledger: Ledger
    llm: LLM | None = None
    notes: list[str] = field(default_factory=list)

    def run_batch(self, paths: list[Path], on_result=None) -> list[RunResult]:
        """Decide a folder. Invoices are first grouped by vendor and invoice number, so an original whose revision is
        in the same batch is held with it instead of being paid before the revision is read."""
        superseded = superseded_in_batch(paths)
        results = []
        for p in paths:
            results.append(self.run(p, superseded.get(p)))
            if on_result:
                on_result(results[-1])
        return results

    def run(self, path: Path, superseded_by: str | None = None) -> RunResult:
        """Decide one file. Running the same file again (same name, same bytes) returns the earlier decision
        and redoes nothing, so a second batch run converges on the first one's ledger and pays nothing new."""
        try:
            sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            sha256 = None  # unreadable: decided below like any other file, so it is held and the batch goes on
        earlier = self.ledger.decided(path.name, sha256) if sha256 else None
        if earlier is not None:
            self.ledger.audit(earlier["trace_id"], "rerun", "orchestrator", "already decided", {"file": path.name, "sha256": sha256})
            return RunResult.model_validate_json(earlier["result_json"]).model_copy(update={"decided_earlier": True})
        trace_id = uuid.uuid4().hex[:12]
        self.notes = []
        audit = lambda stage, actor, verdict, evidence: self.ledger.audit(trace_id, stage, actor, verdict, evidence)
        self.ledger.start_run(trace_id, path.name, sha256)
        try:
            result = self._run(trace_id, path, audit, superseded_by)
        except Exception as e:  # last line of defense: one bad invoice never stops a batch
            self._safe_audit(audit, "error", "orchestrator", "exception", {"error": repr(e), "traceback": traceback.format_exc()})
            sent = self.ledger.conn.execute("SELECT * FROM payments WHERE trace_id = ?", (trace_id,)).fetchone()
            paid_note = (f"A payment of {sent['amount']} {sent['currency']} ({sent['status']}, transfer {sent['confirmation']}) was already made for this run; verify it before acting."
                         if sent else "Nothing was paid.")
            result = RunResult(trace_id=trace_id, file=path.name, outcome=Outcome.HELD, error=repr(e),
                               reasons=[f"The system hit an internal error ({type(e).__name__}) while processing this file. {paid_note}"],
                               next_steps=[Step(who=Team.AP, what="Process this invoice by hand and report the error to IT.")])
        result.notes = self.notes
        self._finish(result, audit)
        return result

    @staticmethod
    def _safe_audit(audit, *args) -> None:
        try:
            audit(*args)
        except Exception:
            pass  # the error path must not raise; the run row and review queue still record the failure

    def _run(self, trace_id: str, path: Path, audit, superseded_by: str | None = None) -> RunResult:
        llm_label = self.llm.label if self.llm else "off"
        try:
            doc = read_document(path)
        except UnreadableDocument as e:
            flag = Flag(code=FlagCode.UNREADABLE_DOCUMENT, field="document", message=f"The file could not be read ({e})",
                        action="Open the original file and enter the invoice by hand, or ask the vendor to send it again.")
            audit("ingest", "reader", "unreadable", {"error": str(e)})
            r = RunResult(trace_id=trace_id, file=path.name, flags=[flag], outcome=Outcome.HELD, llm=llm_label, confidence=0.0)
            r.reasons, r.also_found, r.next_steps = explain(r)
            return r
        audit("ingest", "reader", "read", {"kind": doc.kind, "sha256": doc.sha256, "chars": len(doc.text)})

        inv = parse(doc)
        audit("extract", f"parser:{doc.kind}", "parsed", {"invoice": inv.model_dump(mode="json")})
        if self.llm is not None and doc.kind in ("text", "pdf"):
            inv = self._llm_extract(inv, doc.text, audit)

        val = validate(inv, doc.text, self.ref, self.ledger, trace_id, doc.sha256)
        flags = val.flags
        if superseded_by:
            flags.append(Flag(code=FlagCode.SUPERSEDED_BY_REVISION, field="invoice_number",
                              message=f"A revised version of {inv.invoice_number}, {superseded_by}, is in the same batch, so this earlier version is not paid",
                              action=f"Confirm with whoever placed the order which version stands, then pay that one only ({superseded_by} or this file).",
                              evidence={"revision_file": superseded_by}))
        tier = tier_for(inv.total)
        audit("validate", "validator", f"{len(flags)} flags", {"flags": [f.model_dump(mode="json") for f in flags], "vendor": val.vendor.__dict__,
                                                               "computed_subtotal": str(val.computed_subtotal), "confidence": val.confidence, "tier": tier})
        result = RunResult(trace_id=trace_id, file=path.name, kind=doc.kind, invoice=inv, flags=flags, tier=tier,
                           vendor_id=val.vendor.vendor_id, vendor_master_name=val.vendor.name, confidence=val.confidence, llm=llm_label,
                           outcome=Outcome.HELD)

        gated = gate(flags)
        if gated is not None:
            rule = Decision(actor="policy:gate", verdict=Verdict.REJECT if gated is Outcome.REJECTED else Verdict.NEEDS_HUMAN,
                            rationale=_gate_reason(flags, gated))
            result.decisions = [rule]
            audit("approve", "policy:gate", gated.value, {"blocking": [f.code for f in flags if f.severity in (Severity.BLOCK, Severity.REVIEW)]})
            result.outcome = gated
        else:
            verdict = self._approve(result, inv, flags, tier, path.name, trace_id, audit)
            result.outcome = VERDICT_OUTCOME[verdict]

        if result.outcome is Outcome.PAID:
            self._pay(result, inv, val.vendor, trace_id, audit)
        result.reasons, result.also_found, result.next_steps = explain(result)
        return result

    def _llm_extract(self, det: Invoice, text: str, audit) -> Invoice:
        try:
            llm_inv, retries = agents.llm_extract(self.llm, text)
        except CassetteMiss as e:
            self.notes.append("LLM extraction skipped: no recorded response for this document (deterministic parse used).")
            audit("extract", "llm", "skipped", {"reason": "cassette miss", "key": str(e)})
            return det
        except (StructuredOutputError, LLMError) as e:
            self.notes.append(f"LLM extraction failed ({type(e).__name__}); deterministic parse used.")
            audit("extract", "llm", "failed", {"error": repr(e)})
            return det
        merged, disagreements = agents.reconcile(det, llm_inv)
        audit("extract", self.llm.label, "reconciled", {"invoice": merged.model_dump(mode="json"), "llm_invoice": llm_inv.model_dump(mode="json"), "disagreements": disagreements, "schema_retries": retries})
        if disagreements:
            self.notes.append(f"Parser and LLM disagree on: {', '.join(disagreements)}.")
        return merged

    def _approve(self, result: RunResult, inv: Invoice, flags: list[Flag], tier: Tier, file: str, trace_id: str, audit) -> Verdict:
        if tier is Tier.AUTO:
            d = Decision(actor="policy:auto-approve", verdict=Verdict.APPROVE, rationale=f"Total {money(inv.total, inv.currency)} is under the $5,000 auto-approval limit and no checks failed.")
            result.decisions = [d]
            audit("approve", d.actor, d.verdict, {"rationale": d.rationale})
            return d.verdict
        ctx = agents.ApprovalContext(inv, flags, tier, file, self.ref, self.ledger, trace_id)

        def record(decision: Decision, evidence: dict) -> None:
            result.decisions.append(decision)
            audit("approve" if "critic" not in decision.actor else "critique", decision.actor, decision.verdict,
                  {"rationale": decision.rationale, "changed_from": decision.changed_from, **evidence})

        if self.llm is None:
            d = agents.rules_approver(ctx)
            record(d, {})
            return d.verdict
        try:
            _, verdict = agents.approval_loop(self.llm, ctx, record)
            return verdict
        except CassetteMiss as e:
            self.notes.append("LLM approval skipped: no recorded response for this request; rules approver used.")
            audit("approve", "llm", "skipped", {"reason": "cassette miss", "key": str(e)})
            result.decisions = []
            d = agents.rules_approver(ctx)
            record(d, {})
            return d.verdict
        except (StructuredOutputError, LLMError) as e:
            d = Decision(actor="policy:llm-failure", verdict=Verdict.NEEDS_HUMAN, rationale=f"The approval agent failed ({type(e).__name__}); fail safe to a human.")
            record(d, {"error": repr(e)})
            return d.verdict

    def _pay(self, result: RunResult, inv: Invoice, vendor: VendorMatch, trace_id: str, audit) -> None:
        try:
            p: PaymentResult = pay(self.ledger, trace_id, vendor.vendor_id, vendor.name or inv.vendor_name or "", inv.invoice_number, inv.total, inv.currency)
        except PaymentRefused as e:
            audit("pay", "payment", "refused", {"reason": str(e)})
            result.outcome = Outcome.HELD
            result.decisions.append(Decision(actor="payment:guard", verdict=Verdict.NEEDS_HUMAN, rationale=str(e)))
            return
        result.payment = {"status": p.status, "idempotency_key": p.idempotency_key, "transfer_id": p.transfer_id,
                          "amount": str(p.amount), "currency": p.currency, "payee": p.payee, "first_trace_id": p.first_trace_id}
        audit("pay", "payment", p.status, result.payment)
        if p.status == "already_paid":
            result.outcome = Outcome.HELD
            result.decisions.append(Decision(actor="payment:idempotency", verdict=Verdict.NEEDS_HUMAN,
                                             rationale=f"Idempotency key already used by trace {p.first_trace_id} (transfer {p.transfer_id}); no second payment made."))

    def _finish(self, r: RunResult, audit) -> None:
        inv = r.invoice
        vkey = r.vendor_id or norm.vendor_key(inv.vendor_name if inv else None)
        self._safe_audit(audit, "decision", "orchestrator", r.outcome.value, {"tier": r.tier, "reason": r.reason, "next_steps": [s.model_dump() for s in r.next_steps],
                         "flags": [f.code for f in r.flags], "decisions": [d.model_dump(mode="json") for d in r.decisions], "payment": r.payment})
        self.ledger.finish_run(r.trace_id, invoice_number=inv.invoice_number if inv else None, vendor_key=vkey,
                               vendor_name=inv.vendor_name if inv else None, invoice_date=str(inv.invoice_date) if inv and inv.invoice_date else None,
                               total=str(inv.total) if inv and inv.total is not None else None, currency=inv.currency if inv else None,
                               tier=r.tier.value if r.tier else None, outcome=r.outcome.value, reason=r.reason,
                               confidence=r.confidence, result_json=r.model_dump_json(), lines_sig=lines_signature(inv) if inv else None)
        if r.outcome is Outcome.HELD:
            review_flags = [f for f in r.flags if f.severity in (Severity.REVIEW, Severity.BLOCK)] or r.flags
            self.ledger.enqueue_review(r.trace_id, file=r.file, invoice_number=inv.invoice_number if inv else None,
                                       vendor_name=inv.vendor_name if inv else None, total=str(inv.total) if inv and inv.total is not None else None,
                                       currency=inv.currency if inv else None, confidence=r.confidence,
                                       reasons_json=_json([f.message for f in review_flags] or [d.rationale for d in r.decisions[-1:]] or [r.reason]),
                                       flagged_fields_json=_json(sorted({f.field for f in review_flags if f.field})))


def _json(v) -> str:
    import json
    return json.dumps(v)


def _gate_reason(flags: list[Flag], outcome: Outcome) -> str:
    sev = Severity.BLOCK if outcome is Outcome.REJECTED else Severity.REVIEW
    codes = sorted({f.code.value for f in flags if f.severity is sev})
    action = "Rejected by rule" if outcome is Outcome.REJECTED else "Held for a person by rule"
    return f"{action}: {', '.join(codes)}. The approval agent is not consulted when data is unclear or a hard check fails."


def explain(r: RunResult) -> tuple[list[str], list[str], list[Step]]:
    """Why the invoice ended where it did, in plain English, and what a person does next and who.
    Built from the checks that decided the outcome; vendor and amount are shown alongside, not repeated here."""
    last = r.decisions[-1] if r.decisions else None
    if r.outcome is Outcome.PAID:
        payee = (r.vendor_master_name or r.invoice.vendor_name).rstrip(".")
        if last.actor == "policy:auto-approve":
            why = "Every check passed and the amount is under $5,000, so it was approved automatically."
        else:
            limits = "$5,000 to $25,000" if r.tier is Tier.VP else "over $25,000"
            if last.actor.endswith("-rules"):
                why = (f"Every check passed. Amounts of {limits} need {r.tier.value.upper()} sign-off; in this demo that sign-off "
                       "is automatic for an invoice that passes every check, and no person reviewed it.")
            else:
                why = f"Every check passed. Amounts of {limits} need {r.tier.value.upper()} sign-off, and the AI reviewer standing in for the {r.tier.value.upper()} approved it."
        return [why], [], [Step(who="No one", what=f"Nothing to do. The money was sent to {payee}.")]
    uncertain = any(f.code in UNCERTAIN_EXTRACTION for f in r.flags)
    deciding = {Severity.BLOCK} if r.outcome is Outcome.REJECTED else {Severity.REVIEW} | ({Severity.BLOCK} if uncertain else set())
    decisive = [f for f in r.flags if f.severity in deciding]
    why = [f.message.rstrip(".") + "." for f in decisive] or ([last.rationale] if last else [])
    if r.outcome is Outcome.REJECTED:
        also = [f.message.rstrip(".") + "." for f in r.flags if f.severity is Severity.REVIEW]
        fraud = [f for f in r.flags if f.code is FlagCode.FRAUD_SIGNALS]
        # Possible fraud: the sender is not to be contacted through the invoice, so the vendor-facing steps are dropped.
        acting = fraud or [f for f in r.flags if f.code is FlagCode.MISSING_VENDOR] + decisive
        return why, also, _steps(acting) or [Step(who=Team.AP, what="Send the vendor the reason above.")]
    return why, [], _steps(decisive) or [Step(who=Team.AP, what="Read the approver's notes and decide whether to pay.")]


def _steps(flags: list[Flag]) -> list[Step]:
    seen = dict.fromkeys((OWNER.get(f.code, Team.AP), f.action) for f in flags if f.action)
    # A suspected impersonation or fraud is checked before anyone works on the rest of the invoice.
    return [Step(who=who, what=what) for who, what in sorted(seen, key=lambda s: s[0] is not Team.SECURITY)]


def _sentences(parts: list[str]) -> str:
    return " ".join(p.rstrip(".") + "." for p in parts)


def superseded_in_batch(paths: list[Path]) -> dict[Path, str]:
    """Earlier versions of an invoice whose revision is in the same batch, mapped to the revision's file name.
    Versions are grouped by vendor and invoice number; identical copies are not versions (the duplicate check rejects them).
    The version with the highest revision label stands; files that cannot be read are left to the pipeline."""
    groups: dict[tuple[str, str], list[tuple[str, str, Path]]] = {}
    for p in paths:
        try:
            doc = read_document(p)
            inv = parse(doc)
        except Exception:
            continue
        if inv.invoice_number and inv.vendor_name:
            groups.setdefault((norm.vendor_key(inv.vendor_name), inv.invoice_number), []).append((inv.revision or "", doc.sha256, p))
    out = {}
    for versions in groups.values():
        latest = max(versions, key=lambda v: v[0])
        if not latest[0]:
            continue  # no revision label: two different documents under one number are the duplicate check's to judge
        for rev, sha, p in versions:
            if rev < latest[0] and sha != latest[1]:
                out[p] = latest[2].name
    return out


def collect(path: Path) -> list[Path]:
    if path.is_dir():
        return sorted(p for p in path.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED)
    return [path]
