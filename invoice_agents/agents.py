"""LLM agents: extraction (reads messy text), approver (VP/CFO persona with tools), and critics.

The agents reason; they never compute money or bypass policy. Their outputs are schema-validated,
and the orchestrator only acts on verdicts the deterministic gate already allows.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from . import ingest, normalize as norm
from .domain import (AUTO_APPROVE_BELOW, VP_MAX, Correction, Decision, Flag, Invoice, Tier, Verdict,
                     critique_rounds)
from .llm import LLM, Tool, run_tool_agent, structured
from .store import Ledger, Reference

# --- extraction -----------------------------------------------------------------------------------


class LLMLine(BaseModel):
    description: str = Field(description="Item name exactly as printed, without the note")
    quantity: str = Field(description="Quantity as a decimal string, sign preserved")
    unit_price: str | None = Field(None, description="Unit price as a decimal string, no currency symbol")
    amount: str | None = Field(None, description="Line amount as printed, decimal string")
    note: str | None = Field(None, description="Per-line note such as 'rush order' or 'Volume discount'")


class LLMExtraction(BaseModel):
    invoice_number: str | None
    revision: str | None = None
    vendor_name: str | None = Field(description="The seller's name exactly as printed (keep misspellings); never the buyer")
    invoice_date: str | None = Field(description="YYYY-MM-DD, or null if absent or not a real date")
    due_date: str | None = Field(description="YYYY-MM-DD, or null if absent or not a calendar date")
    due_date_as_printed: str | None = Field(description="The due date text exactly as printed, e.g. 'yesterday'")
    currency: str | None = Field(description="ISO 4217 code, inferred from symbols or codes in the document")
    payment_terms: str | None
    line_items: list[LLMLine]
    subtotal: str | None
    tax_rate: str | None = Field(None, description="Decimal fraction, e.g. 0.05")
    tax: str | None
    shipping: str | None
    total: str | None
    notes: str | None
    corrections: list[Correction] = Field(description="Every character you repaired, e.g. OCR 'O' read as '0'")


EXTRACTION_PROMPT = """You extract accounts-payable invoices for Acme Corp (the buyer).
Copy values exactly as printed; repair only obvious OCR confusions inside numbers or dates (letter O for zero,
lowercase l for one) and list every repair in `corrections`. Never invent a value: use null when a field is
absent or unreadable, and never turn relative dates like 'yesterday' into a calendar date. Return JSON only."""

_RECONCILED = ("invoice_number", "vendor_name", "invoice_date", "due_date", "currency", "payment_terms",
               "subtotal", "tax", "shipping", "total")


def llm_extract(llm: LLM, text: str) -> tuple[Invoice, int]:
    out, retries = structured(llm, [{"role": "system", "content": EXTRACTION_PROMPT},
                                    {"role": "user", "content": f"Document text:\n<<<\n{text}\n>>>"}], LLMExtraction)
    mapping = out.model_dump(exclude={"line_items", "corrections"})
    mapping["vendor"] = mapping.pop("vendor_name")
    mapping["date"] = mapping.pop("invoice_date")
    mapping["due_date"] = mapping.pop("due_date") or mapping.pop("due_date_as_printed")
    items = [{"item": l.description, "quantity": l.quantity, "unit_price": l.unit_price, "amount": l.amount, "note": l.note} for l in out.line_items]
    inv = ingest._from_mapping(mapping, items, text, 0.85)
    inv.corrections = out.corrections + inv.corrections
    return inv, retries


def reconcile(det: Invoice, llm_inv: Invoice) -> tuple[Invoice, list[str]]:
    """Deterministic parse wins where it found a value; the LLM fills gaps; any disagreement lowers confidence."""
    merged = det.model_copy(deep=True)
    disagreements = []
    for name in _RECONCILED:
        d, l = getattr(det, name), getattr(llm_inv, name)
        if d is None and l is not None and name not in det.unparsed:
            setattr(merged, name, l)
            merged.confidence[name] = llm_inv.confidence.get(name, 0.85)
        elif d is not None and l is not None and d != l:
            disagreements.append(name)
            merged.confidence[name] = min(merged.confidence.get(name, 1.0), 0.5)
    key = lambda inv: Counter((x.sku.lower(), x.quantity, x.unit_price) for x in inv.line_items)
    if not det.line_items and llm_inv.line_items:
        merged.line_items = llm_inv.line_items
        merged.confidence["line_items"] = 0.85
    elif llm_inv.line_items and key(det) != key(llm_inv):
        disagreements.append("line_items")
        merged.confidence["line_items"] = 0.5
    seen = {(c.field, c.raw) for c in merged.corrections}
    merged.corrections += [c for c in llm_inv.corrections if (c.field, c.raw) not in seen and not any(c.raw == s[1] for s in seen)]
    return merged, disagreements


# --- approval -------------------------------------------------------------------------------------


class ApprovalOutput(BaseModel):
    verdict: Literal["approve", "reject", "needs_human"]
    rationale: str = Field(min_length=20, description="Two to four sentences a non-expert can follow")
    evidence: list[str] = Field(description="Facts you verified with tools, e.g. 'GadgetX stock 5 (lookup_inventory)'")
    concerns: list[str] = Field(default_factory=list)


class CritiqueOutput(BaseModel):
    agree: bool
    verdict: Literal["approve", "reject", "needs_human"] = Field(description="The verdict you believe is correct")
    issues: list[str] = Field(description="Specific problems with the decision or its evidence; empty if none")
    rationale: str = Field(min_length=20)


POLICY_TEXT = f"""Acme AP approval policy (enforced in code before you see the invoice):
- Under ${AUTO_APPROVE_BELOW:,} with no issues: auto-approved without you. ${AUTO_APPROVE_BELOW:,}-${VP_MAX:,}: VP review. Over ${VP_MAX:,}: CFO review plus a second critique.
- Always escalated to at least VP: new or unknown vendor, non-USD currency, due date earlier than payment terms allow, unit price over catalog by more than 10%.
- Blocking problems (unknown items, quantity over stock) and unclear data (missing fields, OCR repairs, duplicates, fraud signals) never reach you; they are rejected or sent to a human by rule.
- You decide approve, reject, or needs_human for what remains. Approve only when the invoice is consistent with inventory, the vendor's history, and the catalog. Payment amount is fixed by code; you cannot change it."""

APPROVER_SYSTEM = {
    Tier.VP: "You are the VP of Operations at Acme Corp reviewing an invoice routed to you for approval.",
    Tier.CFO: "You are the CFO of Acme Corp reviewing a high-value invoice routed to you for approval.",
}
CRITICS = [
    ("controller", "You are Acme's AP controller. Critique the approver's decision: check every claim against the tools, look for anything the approver missed (price premiums, partial-stock risk, unusual quantities, vendor history), and say whether you agree."),
    ("risk", "You are Acme's treasury and fraud-risk reviewer, the second critique required for CFO-tier invoices. Look for fraud patterns, cash-exposure risk, and anything that should stop or delay a payment of this size."),
]
MAX_REFLECTIONS = 2


@dataclass
class ApprovalContext:
    invoice: Invoice
    flags: list[Flag]
    tier: Tier
    file: str
    ref: Reference
    ledger: Ledger
    trace_id: str

    def brief(self) -> str:
        inv = self.invoice.model_dump(mode="json", exclude={"confidence", "unparsed", "corrections"})
        flags = [{"code": f.code.value, "severity": f.severity.value, "detail": f.message} for f in self.flags]
        return json.dumps({"tier": self.tier.value, "invoice": inv, "validation_flags": flags}, indent=1)

    def tools(self) -> dict[str, tuple[Tool, object]]:
        def lookup_inventory(sku: str) -> dict:
            item = self.ref.item(norm.sku(sku)[0])
            return {"found": False, "sku": sku} if item is None else {"found": True, "sku": item.sku, "stock": item.stock, "catalog_unit_price": str(item.unit_price)}

        def lookup_vendor(name: str) -> dict:
            m = self.ref.match_vendor(name)
            return {"match": m.kind, "vendor_id": m.vendor_id, "master_name": m.name, "similarity": round(m.score, 3), "default_currency": m.currency}

        def vendor_history(name: str) -> dict:
            key = self.ref.match_vendor(name).vendor_id or norm.vendor_key(name)
            rows = [r for r in self.ledger.runs() if r["vendor_key"] == key and r["trace_id"] != self.trace_id and r["outcome"]]
            return {"prior_invoices": [{"file": r["file"], "invoice_number": r["invoice_number"], "total": r["total"],
                                        "currency": r["currency"], "outcome": r["outcome"]} for r in rows]}

        def approval_policy() -> dict:
            return {"policy": POLICY_TEXT}

        s = lambda **props: {"type": "object", "properties": {k: {"type": "string", "description": v} for k, v in props.items()}, "required": list(props)}
        return {
            "lookup_inventory": (Tool("lookup_inventory", "Current stock and catalog unit price for a SKU from the inventory database.", s(sku="SKU, e.g. WidgetA")), lookup_inventory),
            "lookup_vendor": (Tool("lookup_vendor", "Match a vendor name against the approved vendor master.", s(name="Vendor name as printed")), lookup_vendor),
            "vendor_history": (Tool("vendor_history", "Invoices previously processed for this vendor and what happened to them.", s(name="Vendor name")), vendor_history),
            "approval_policy": (Tool("approval_policy", "The approval policy and thresholds.", {"type": "object", "properties": {}}), approval_policy),
        }


def _final_tool(name: str, shape: type[BaseModel]) -> Tool:
    return Tool(name, "Submit your final structured answer. Call exactly once when done.", shape.model_json_schema())


def run_approver(llm: LLM, ctx: ApprovalContext, critique: CritiqueOutput | None = None, previous: Verdict | None = None) -> tuple[Decision, dict]:
    prompt = f"{POLICY_TEXT}\n\nInvoice routed to you ({ctx.tier.value.upper()} tier):\n{ctx.brief()}\n\nVerify what matters with the tools, then call submit_decision."
    if critique is not None:
        prompt += (f"\n\nYou previously decided '{previous.value}'. A reviewer disagrees and recommends '{critique.verdict}':\n"
                   + "\n".join(f"- {i}" for i in critique.issues) + f"\n{critique.rationale}\nReconsider. Keep your verdict only if the critique is wrong.")
    result = run_tool_agent(llm, APPROVER_SYSTEM[ctx.tier], prompt, ctx.tools(), _final_tool("submit_decision", ApprovalOutput), ApprovalOutput)
    out = result.output
    verdict = Verdict(out.verdict)
    actor = f"{ctx.tier.value}-approver"
    decision = Decision(actor=actor, verdict=verdict, rationale=out.rationale,
                        changed_from=previous if previous is not None and previous != verdict else None)
    return decision, {"evidence": out.evidence, "concerns": out.concerns, "tool_calls": result.tool_calls, "schema_retries": result.retries}


def run_critic(llm: LLM, ctx: ApprovalContext, critic: tuple[str, str], decision: Decision, evidence: dict) -> tuple[CritiqueOutput, dict]:
    name, system = critic
    prompt = (f"{POLICY_TEXT}\n\nInvoice:\n{ctx.brief()}\n\nApprover decision: {decision.verdict.value}\nRationale: {decision.rationale}\n"
              f"Evidence cited: {json.dumps(evidence.get('evidence', []))}\n\nVerify with the tools, then call submit_critique.")
    result = run_tool_agent(llm, system, prompt, ctx.tools(), _final_tool("submit_critique", CritiqueOutput), CritiqueOutput)
    return result.output, {"tool_calls": result.tool_calls, "schema_retries": result.retries}


def rules_approver(ctx: ApprovalContext) -> Decision:
    """Used when no LLM is available. Everything blocking was already gated, so the rule approves and says why."""
    escalations = [f.message for f in ctx.flags]
    reason = f"No blocking or unclear-data issues. {ctx.tier.value.upper()} tier by amount"
    reason += f"; escalations reviewed and accepted: {'; '.join(escalations)}." if escalations else "."
    return Decision(actor=f"{ctx.tier.value}-rules", verdict=Verdict.APPROVE, rationale=reason + " (Rules-only mode: no LLM configured.)")


def approval_loop(llm: LLM, ctx: ApprovalContext, record) -> tuple[list[Decision], Verdict]:
    """Approver decides; each required critic reviews; on disagreement the approver reflects and may change
    its verdict. No consensus after MAX_REFLECTIONS rounds sends the invoice to a human."""
    decision, evidence = run_approver(llm, ctx)
    record(decision, evidence)
    decisions = [decision]
    for critic in CRITICS[: critique_rounds(ctx.tier)]:
        for _ in range(MAX_REFLECTIONS):
            critique, cev = run_critic(llm, ctx, critic, decision, evidence)
            c_decision = Decision(actor=f"critic:{critic[0]}", verdict=Verdict(critique.verdict),
                                  rationale=("Agrees. " if critique.agree else "Disagrees: " + "; ".join(critique.issues) + ". ") + critique.rationale)
            record(c_decision, {**cev, "agree": critique.agree, "issues": critique.issues})
            decisions.append(c_decision)
            if critique.agree or critique.verdict == decision.verdict.value:
                break
            decision, evidence = run_approver(llm, ctx, critique=critique, previous=decision.verdict)
            record(decision, evidence)
            decisions.append(decision)
            if decision.verdict.value == critique.verdict:
                break
        else:
            deadlock = Decision(actor="policy:no-consensus", verdict=Verdict.NEEDS_HUMAN,
                                rationale=f"Approver and {critic[0]} critic still disagree after {MAX_REFLECTIONS} rounds; a human decides.")
            record(deadlock, {})
            decisions.append(deadlock)
            return decisions, Verdict.NEEDS_HUMAN
    return decisions, decision.verdict
