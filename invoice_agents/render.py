"""Rich terminal output. Each invoice gets a card that answers: what happened, why, and what next."""

from __future__ import annotations

import json
from decimal import Decimal

from rich.console import Console, Group, JustifyMethod
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .agents import Suggestion
from .domain import FlagCode, Outcome, Severity, Verdict, deciding, gate, read_field_by_field
from .domain import money as _money
from .orchestrator import RunResult

OUTCOME_STYLE = {
    Outcome.PAID: ("PAID", "green"),
    Outcome.REJECTED: ("REJECTED", "red"),
    Outcome.HELD: ("HELD FOR REVIEW", "yellow"),
}
SEVERITY_STYLE = {Severity.BLOCK: ("✖", "red"), Severity.REVIEW: ("?", "yellow"), Severity.INFO: ("·", "dim")}


def money(amount, currency: str | None) -> str:
    return "—" if amount in (None, "") else _money(amount, currency)


def card(r: RunResult) -> Panel:
    label, color = OUTCOME_STYLE[r.outcome]
    inv = r.invoice
    rows = Table.grid(padding=(0, 2))
    rows.add_column(style="bold", no_wrap=True)
    rows.add_column()
    rows.add_row("Why", Text(r.reason))
    rows.add_row("Next", Text("\n".join(f"{s.who}: {s.what}" for s in r.next_steps)))
    if inv is not None:
        vendor = inv.vendor_name or "[red]missing[/red]"
        if r.vendor_id:
            vendor += f"  [dim](master {r.vendor_id}: {r.vendor_master_name})[/dim]"
        due = inv.due_date or (repr(inv.unparsed["due_date"]) if "due_date" in inv.unparsed else "[red]missing[/red]")
        facts = [
            f"vendor {vendor}",
            f"invoice {inv.invoice_number or '[red]missing[/red]'}",
            f"dated {inv.invoice_date or inv.unparsed.get('invoice_date', '—')}",
            f"due {due}",
            inv.payment_terms or "no terms",
        ]
        rows.add_row("Extracted", " · ".join(facts))
        if inv.line_items:
            lines = Table(box=None, padding=(0, 1), show_header=True, header_style="dim")
            item_columns: list[tuple[str, JustifyMethod]] = [
                ("item", "left"),
                ("qty", "right"),
                ("unit", "right"),
                ("amount", "right"),
                ("note", "left"),
            ]
            for c, j in item_columns:
                lines.add_column(c, justify=j)
            for li in inv.line_items:
                amount = (
                    li.amount
                    if li.amount is not None
                    else (li.quantity * li.unit_price if li.unit_price is not None else None)
                )
                lines.add_row(
                    li.description,
                    f"{li.quantity:g}",
                    money(li.unit_price, inv.currency),
                    money(amount, inv.currency),
                    li.note or "",
                )
            rows.add_row("Lines", lines)
        totals = " · ".join(
            f"{k} {money(getattr(inv, k), inv.currency)}"
            for k in ("subtotal", "tax", "shipping", "total")
            if getattr(inv, k) is not None
        )
        rows.add_row("Totals", totals or "—")
    if r.flags:
        checks = Table.grid(padding=(0, 1))
        for f in sorted(r.flags, key=lambda f: list(Severity).index(f.severity), reverse=True):
            icon, style = SEVERITY_STYLE[f.severity]
            checks.add_row(
                Text(icon, style=style),
                Text(f.code.value, style=style),
                Text(f.severity.value, style="dim"),
                Text(f.message),
            )
        rows.add_row("Checks", checks)
    else:
        rows.add_row("Checks", "[green]✔ all checks passed[/green]")
    if r.decisions:
        trail = Table.grid(padding=(0, 1))
        for d in r.decisions:
            changed = f" [magenta](changed from {d.changed_from.value})[/magenta]" if d.changed_from else ""
            trail.add_row(
                Text(d.actor, style="bold"),
                Text(f"→ {d.verdict.value}", style=_verdict_style(d.verdict)),
                Text.from_markup(changed),
                Text(d.rationale),
            )
        rows.add_row(f"Approval{' (' + r.tier.value.upper() + ' tier)' if r.tier else ''}", trail)
    if r.payment:
        p = r.payment
        rows.add_row(
            "Payment",
            f"{p['status']} · {money(p['amount'], p['currency'])} to {p['payee']} · transfer {p['transfer_id']} · "
            f"idempotency key {p['idempotency_key'][:12]}…",
        )
    if r.suggestion:
        rows.add_row("AI suggestion", Text(suggestion_words(r.suggestion), style="cyan"))
    for note in r.notes:
        rows.add_row("Note", Text(note, style="dim"))
    if r.error:
        rows.add_row("Error", Text(r.error, style="red"))
    conf = f"confidence {r.confidence:.2f}" if r.confidence is not None else ""
    title = f"[bold]{r.file}[/bold]" + (f" · {inv.invoice_number}" if inv and inv.invoice_number else "")
    return Panel(
        Group(Text(f" {label} ", style=f"bold reverse {color}"), rows),
        title=title,
        title_align="left",
        subtitle=f"[dim]trace {r.trace_id} · {conf} · llm {r.llm}[/dim]",
        subtitle_align="left",
        border_style=color,
        padding=(0, 1),
    )


SUGGESTED = {"pay": "pay it", "reject": "reject it", "keep_holding": "keep it held"}


def suggestion_words(s: Suggestion) -> str:
    """The advisor's suggestion in one line, labelled so it is never read as a person's review."""
    quotes = "; ".join(f"“{c.quote}” ({c.source})" for c in s.evidence)
    return (
        f"Suggestion from the AI advisor ({s.by}), not a person's review: {SUGGESTED[s.action]}. {s.rationale} "
        f"Before confirming: {s.next_step}" + (f" Evidence: {quotes}." if quotes else "")
    )


def _verdict_style(v: Verdict) -> str:
    return {Verdict.APPROVE: "green", Verdict.REJECT: "red", Verdict.NEEDS_HUMAN: "yellow"}[v]


SHORT = {
    FlagCode.UNREADABLE_DOCUMENT: "file unreadable",
    FlagCode.MISSING_VENDOR: "no vendor",
    FlagCode.MISSING_INVOICE_NUMBER: "no invoice number",
    FlagCode.MISSING_TOTAL: "no total",
    FlagCode.MISSING_DUE_DATE: "no due date",
    FlagCode.MISSING_PAYMENT_TERMS: "no terms",
    FlagCode.UNPARSEABLE_DATE: "date not a real date",
    FlagCode.OCR_CORRECTION: "letters where digits belong",
    FlagCode.LOW_CONFIDENCE: "low confidence",
    FlagCode.UNKNOWN_VENDOR: "unknown vendor",
    FlagCode.VENDOR_NAME_MISMATCH: "vendor name mismatch",
    FlagCode.UNKNOWN_ITEM: "item not in catalog",
    FlagCode.NO_CATALOG_ITEMS: "no catalog items",
    FlagCode.OUT_OF_STOCK: "not a product we buy",
    FlagCode.QTY_EXCEEDS_STOCK: "quantity over stock",
    FlagCode.NONPOSITIVE_QUANTITY: "negative quantity",
    FlagCode.LINE_MATH_MISMATCH: "line math wrong",
    FlagCode.SUBTOTAL_MISMATCH: "subtotal wrong",
    FlagCode.TAX_MISMATCH: "tax wrong",
    FlagCode.TOTAL_MISMATCH: "total doesn't add up",
    FlagCode.NEGATIVE_TOTAL: "non-positive total",
    FlagCode.PRICE_VARIANCE: "price over catalog",
    FlagCode.NON_USD_CURRENCY: "non-USD",
    FlagCode.DUE_BEFORE_TERMS: "due earlier than terms",
    FlagCode.FRAUD_SIGNALS: "fraud signals",
    FlagCode.DUPLICATE_INVOICE: "duplicate copy",
    FlagCode.REVISED_INVOICE: "revision of earlier invoice",
    FlagCode.POSSIBLE_DUPLICATE: "possible duplicate",
    FlagCode.MISSING_LINE_ITEMS: "no line items",
    FlagCode.UNSUPPORTED_CHARGES: "unsupported charges",
    FlagCode.SUPERSEDED_BY_REVISION: "revised version in this batch",
    FlagCode.INTERPRETATION: "read with care",
    FlagCode.AMOUNT_WORDS_MISMATCH: "words and digits differ",
    FlagCode.CREDIT_MEMO: "credit memo",
    FlagCode.PAYEE_MISMATCH: "pay someone else",
    FlagCode.PROMPT_INJECTION: "instructions to the system",
    FlagCode.NOT_A_BILL: "not a bill to pay",
    FlagCode.BILLED_TO_OTHER: "billed to another company",
    FlagCode.FRACTIONAL_QUANTITY: "part of a unit billed",
    FlagCode.VENDOR_CURRENCY_MISMATCH: "not the vendor's currency",
    FlagCode.PRESSURE_LANGUAGE: "urgency",
    FlagCode.SPLIT_BELOW_TIER: "split under a limit",
    FlagCode.FUTURE_DATED: "dated in the future",
    FlagCode.UNGROUNDED_EXTRACTION: "value not in document",
    FlagCode.MULTIPLE_INVOICES: "several invoices in one file",
    FlagCode.INVENTORY_UNAVAILABLE: "inventory unavailable",
    FlagCode.PAYMENT_NOT_CONFIRMED: "bank did not confirm",
}


def short_reason(r: RunResult) -> str:
    if r.outcome is Outcome.PAID:
        last = r.decisions[-1]
        return "auto-approved" if last.actor == "policy:auto-approve" else f"approved by {last.actor}"
    decided = deciding(r.flags, read_field_by_field(r.file, r.kind), r.outcome)
    reasons = list(dict.fromkeys(SHORT[f.code] for f in decided))
    if not reasons and r.decisions:
        return r.decisions[-1].rationale[:80]
    return ", ".join(reasons)


NARROW = 110  # below this many columns the summary stacks file, number and vendor in one cell
SHORT_OUTCOME = {Outcome.PAID: "PAID", Outcome.REJECTED: "REJECTED", Outcome.HELD: "HELD"}


def summary(results: list[RunResult], width: int = 140) -> Table:
    """One row per file. A row decided by an earlier run says so in its reason, so it is not mistaken for this run's."""
    narrow = width < NARROW
    t = Table(title="Batch summary", show_lines=False)
    if narrow:
        columns: list[tuple[str, JustifyMethod, bool]] = [
            ("invoice", "left", False),
            ("amount", "right", True),
            ("outcome", "left", True),
            ("why", "left", False),
        ]
    else:
        columns = [
            ("file", "left", True),
            ("invoice", "left", True),
            ("vendor", "left", False),
            ("amount", "right", True),
            ("tier", "center", True),
            ("outcome", "left", True),
            ("why", "left", False),
        ]
    for name, justify, no_wrap in columns:
        t.add_column(name, justify=justify, overflow="fold", no_wrap=no_wrap)
    for r in results:
        inv = r.invoice
        label, color = OUTCOME_STYLE[r.outcome]
        why = short_reason(r)
        if r.decided_earlier:
            why = f"earlier run: {why}"
        number = inv.invoice_number if inv else "—"
        vendor = (inv.vendor_name if inv else None) or "—"
        amount = money(inv.total if inv else None, inv.currency if inv else None)
        if narrow:
            t.add_row(f"{r.file}\n{number} · {vendor}", amount, Text(SHORT_OUTCOME[r.outcome], style=color), why)
        else:
            t.add_row(
                r.file, number, vendor, amount, r.tier.value.upper() if r.tier else "—", Text(label, style=color), why
            )
    return t


def totals_line(results: list[RunResult]) -> str:
    """Counts for this run.

    Files decided by an earlier run are counted apart, so their payments are never reported as new."""
    earlier = [r for r in results if r.decided_earlier]
    results = [r for r in results if not r.decided_earlier]
    paid = [r for r in results if r.outcome is Outcome.PAID]
    by_currency: dict[str, Decimal] = {}
    for r in paid:
        assert r.payment is not None, "a paid result always carries its payment"
        currency = r.payment["currency"]
        by_currency[currency] = by_currency.get(currency, Decimal(0)) + Decimal(r.payment["amount"])
    paid_text = ", ".join(money(v, k) for k, v in by_currency.items()) or "$0.00"

    def n(o):
        return sum(r.outcome is o for r in results)

    line = (
        f"[green]{n(Outcome.PAID)} paid ({paid_text})[/green] · [red]{n(Outcome.REJECTED)} rejected[/red] · "
        f"[yellow]{n(Outcome.HELD)} held for review[/yellow]"
    )
    return line + (
        f" · [dim]{len(earlier)} already decided by an earlier run, nothing redone or paid again[/dim]"
        if earlier
        else ""
    )


def replay(console: Console, run_row, events) -> bool:
    """Print a run's audit trail and re-derive its outcome from the recorded evidence alone."""
    console.rule(f"[bold]Replay of trace {run_row['trace_id']} · {run_row['file']}")
    t = Table(show_lines=False)
    for c in ("#", "timestamp (UTC)", "stage", "actor", "verdict", "evidence"):
        t.add_column(c, overflow="fold", max_width=70 if c == "evidence" else None)
    for e in events:
        ev = json.loads(e["evidence_json"])
        t.add_row(str(e["seq"]), e["ts"], e["stage"], e["actor"], e["verdict"], _evidence_summary(e["stage"], ev))
    console.print(t)
    derived, why = derive_outcome(events, run_row["file"])
    ok = derived.value == run_row["outcome"]
    console.print(
        f"Recorded outcome: [bold]{run_row['outcome']}[/bold] · re-derived from the stage events alone: "
        f"[bold]{derived.value}[/bold] ({why}) · " + ("[green]✔ reproduced[/green]" if ok else "[red]✖ MISMATCH[/red]")
    )
    return ok


def derive_outcome(events, file: str) -> tuple[Outcome, str]:
    """Recompute the outcome from the validate, approve and pay events, independent of the final summary event."""
    from .domain import VERDICT_OUTCOME, Flag

    by_stage: dict[str, list[dict]] = {}
    for e in events:
        by_stage.setdefault(e["stage"], []).append(
            {"actor": e["actor"], "verdict": e["verdict"], **json.loads(e["evidence_json"])}
        )
    if "error" in by_stage:
        return Outcome.HELD, "internal error recorded"
    if "validate" not in by_stage:
        return Outcome.HELD, "document never validated"
    flags = [Flag(code=FlagCode(f["code"]), message="") for f in by_stage["validate"][-1]["flags"]]
    kind = by_stage["ingest"][-1].get("kind") if "ingest" in by_stage else None
    gated = gate(flags, read_field_by_field(file, kind))
    if gated is not None:
        return gated, f"policy gate on {len(flags)} recorded flags"
    approvals = [e for e in by_stage.get("approve", []) if e["verdict"] in {v.value for v in Verdict}]
    if not approvals:
        return Outcome.HELD, "no approval recorded"
    outcome = VERDICT_OUTCOME[Verdict(approvals[-1]["verdict"])]
    if outcome is not Outcome.PAID:
        return outcome, f"last approval by {approvals[-1]['actor']}"
    pays = by_stage.get("pay", [])
    if not pays or pays[-1]["verdict"] != "sent":
        return Outcome.HELD, "approved but no successful payment event"
    extracted = by_stage["extract"][-1].get("invoice") or by_stage["extract"][-1].get("llm_invoice") or {}
    if pays[-1].get("amount") != extracted.get("total"):
        return (
            Outcome.HELD,
            f"payment amount {pays[-1].get('amount')} differs from extracted total {extracted.get('total')}",
        )
    return Outcome.PAID, f"approved by {approvals[-1]['actor']}, paid {pays[-1]['amount']} {pays[-1]['currency']}"


def _evidence_summary(stage: str, ev: dict) -> str:
    if stage == "validate":
        return (
            f"{len(ev['flags'])} flags: "
            + ", ".join(f["code"] for f in ev["flags"])
            + f"; tier {ev.get('tier')}; confidence {ev.get('confidence')}"
        )
    if stage == "extract":
        inv = ev.get("invoice") or ev.get("llm_invoice") or {}
        return (
            f"{inv.get('invoice_number')} · {inv.get('vendor_name')} · total {inv.get('total')} · "
            f"{len(inv.get('line_items', []))} lines"
            + (f" · disagreements {ev['disagreements']}" if ev.get("disagreements") else "")
        )
    if stage in ("approve", "critique"):
        tools = ", ".join(c["tool"] for c in ev.get("tool_calls", []))
        return (ev.get("rationale") or json.dumps(ev))[:200] + (f" [tools: {tools}]" if tools else "")
    if stage == "decision":
        return ev.get("reason", "")
    if stage == "resolve":
        return f"{ev.get('by')}: {ev.get('note')}"
    return json.dumps(ev, default=str)[:200]
