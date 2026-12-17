"""Validation agent: deterministic checks of an extracted invoice against inventory, vendor master,
arithmetic, policy, and the ledger. Produces flags; never decides an outcome by itself."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from . import normalize as norm
from .domain import (CENT, DUE_DATE_GRACE_DAYS, HOME_CURRENCY, MAX_SHIPPING_SHARE, MAX_TAX_RATE, PRICE_VARIANCE_TOLERANCE,
                     Flag, FlagCode as F, Invoice, money)
from .store import Ledger, Reference, VendorMatch

_FRAUD_PATTERNS = {
    "urgency": r"\burgent\b|\basap\b|\bimmediately\b|\bfinal notice\b",
    "penalty threat": r"avoid (?:late )?(?:fees|penalt\w*)|legal action|service (?:will be )?suspended",
    "wire transfer request": r"\bwire(?:\s+transfer)?\b",
    "unusual payment method": r"gift ?cards?|bitcoin|crypto|western union|zelle",
    "changed bank details": (r"(?:new|updated|changed|different)\s+(?:bank|banking|account|remittance|payment)\s+(?:details|information|info|account|number)"
                             r"|(?:bank|account|banking)\s+(?:details|information)\s+(?:have\s+)?(?:changed|been updated)|remit\s+to\s+(?:our\s+)?new"),
}
FRAUD_SIGNAL_THRESHOLD = 2
STRONG_FRAUD_SIGNALS = {"changed bank details"}  # the classic business-email-compromise move; one is enough
KEY_FIELDS = ("invoice_number", "vendor_name", "invoice_date", "due_date", "total", "line_items")


@dataclass(frozen=True)
class Validation:
    flags: list[Flag]
    vendor: VendorMatch
    computed_subtotal: Decimal
    confidence: float


def validate(inv: Invoice, text: str, ref: Reference, ledger: Ledger, trace_id: str, sha256: str | None) -> Validation:
    flags: list[Flag] = []
    flags += _required_fields(inv)
    flags += _ocr(inv)
    vendor = ref.match_vendor(inv.vendor_name)
    flags += _vendor(inv, vendor, text)
    flags += _items(inv, ref)
    computed, math_flags = _arithmetic(inv)
    flags += math_flags
    flags += _currency_and_terms(inv)
    flags += _fraud(text)
    flags += _duplicates(inv, vendor, ledger, trace_id, sha256)
    explained = {part.split("[")[0] for f in flags if f.field for part in f.field.split(",")}
    low = sorted(k for k, c in inv.confidence.items() if k in KEY_FIELDS and 0 < c < 0.7 and k not in explained)
    if low:
        flags.append(Flag(code=F.LOW_CONFIDENCE, field=",".join(low), message=f"The reader was unsure of: {', '.join(n.replace('_', ' ') for n in low)}",
                          action="Check those fields against the original document and correct them.", evidence={k: inv.confidence[k] for k in low}))
    return Validation(flags, vendor, computed, confidence(inv))


def confidence(inv: Invoice) -> float:
    return round(min(inv.confidence.get(k, 0.0) for k in KEY_FIELDS), 2)


def _required_fields(inv: Invoice) -> list[Flag]:
    out = []
    if not inv.vendor_name:
        out.append(Flag(code=F.MISSING_VENDOR, field="vendor_name", message="The invoice does not say who sent it",
                        action="Find out which vendor sent it and ask them to resend it with their name on it."))
    if not inv.invoice_number:
        out.append(Flag(code=F.MISSING_INVOICE_NUMBER, field="invoice_number", message="The invoice has no invoice number",
                        action="Ask the vendor for the invoice number."))
    if inv.total is None:
        out.append(Flag(code=F.MISSING_TOTAL, field="total", message="The invoice does not state an amount due",
                        action="Ask the vendor for a corrected invoice that states the amount due."))
    if not inv.line_items:
        out.append(Flag(code=F.MISSING_LINE_ITEMS, field="line_items", message="No line items could be read, so nothing could be checked against inventory",
                        action="Open the original document and enter the line items, or ask the vendor for an itemized invoice."))
    for name in ("invoice_date", "due_date"):
        if name in inv.unparsed:
            label = name.replace("_", " ")
            out.append(Flag(code=F.UNPARSEABLE_DATE, field=name, message=f"The {label} is written as '{inv.unparsed[name]}', which is not a calendar date",
                            action=f"Get the real {label} from the vendor.", evidence={"raw": inv.unparsed[name]}))
    if inv.due_date is None and "due_date" not in inv.unparsed:
        out.append(Flag(code=F.MISSING_DUE_DATE, field="due_date", message="The invoice has no due date",
                        action="Confirm the due date with the vendor."))
    if not inv.payment_terms:
        out.append(Flag(code=F.MISSING_PAYMENT_TERMS, field="payment_terms", message="No payment terms are printed, so the due date could not be checked against them. That alone does not stop payment"))
    return out


def _ocr(inv: Invoice) -> list[Flag]:
    if not inv.corrections:
        return []
    fields = sorted({c.field for c in inv.corrections})
    detail = ", ".join(f"'{c.raw}' read as '{c.corrected}'" for c in inv.corrections)
    return [Flag(code=F.OCR_CORRECTION, field=",".join(fields), message=f"Some characters were printed as letters where digits belong: {detail}. The invoice is held until a person confirms those values",
                 action="Compare each repaired value with the original document, then pay or ask the vendor for a clean copy.",
                 evidence={"corrections": [c.model_dump() for c in inv.corrections]})]


def _vendor(inv: Invoice, vendor: VendorMatch, text: str) -> list[Flag]:
    """Only an exact match to the vendor list pays. Anything the invoice says about its own identity, such as
    'formerly X', cannot confirm it: that is what an impersonator would print too."""
    if not inv.vendor_name:
        return []
    if vendor.kind == "fuzzy":
        claim = re.search(r"\b(?:formerly|previously|now known as|f/k/a)\b[^\n)]*", text, re.I)
        said = f". The invoice also says '{claim.group(0).strip()}', which only {vendor.name} can confirm" if claim else ""
        return [Flag(code=F.VENDOR_NAME_MISMATCH, field="vendor_name",
                     message=f"The vendor name '{inv.vendor_name}' is close to, but not the same as, our approved vendor {vendor.name}{said}",
                     action=f"Before paying, confirm with {vendor.name} that they sent this invoice, using contact details from our own records, not ones printed on the invoice. Look-alike names are a common fraud pattern.",
                     evidence={"printed": inv.vendor_name, "candidate": vendor.name, "vendor_id": vendor.vendor_id, "similarity": round(vendor.score, 3)})]
    if vendor.kind == "none":
        return [Flag(code=F.UNKNOWN_VENDOR, field="vendor_name",
                     message=f"{inv.vendor_name} is not on our approved vendor list",
                     action="Verify the company is real and set it up as a vendor (tax ID, bank details) before anything is paid.",
                     evidence={"printed": inv.vendor_name, "closest": vendor.closest, "similarity": round(vendor.score, 3)})]
    return []


def _items(inv: Invoice, ref: Reference) -> list[Flag]:
    out: list[Flag] = []
    totals: dict[str, Decimal] = defaultdict(Decimal)
    lines_by_sku: dict[str, list[int]] = defaultdict(list)
    unknown: list[str] = []
    for i, line in enumerate(inv.line_items):
        item = ref.item(line.sku)
        if line.quantity <= 0:
            out.append(Flag(code=F.NONPOSITIVE_QUANTITY, field=f"line_items[{i}].quantity",
                            message=f"{line.description} is billed with a quantity of {line.quantity}, which is not a real order",
                            action="Ask the vendor to resend a normal invoice; returns and credits belong on a credit memo, not as negative quantities.",
                            evidence={"line": i, "quantity": str(line.quantity)}))
        if line.unit_price is not None and line.amount is not None and abs(line.quantity * line.unit_price - line.amount) > CENT:
            out.append(Flag(code=F.LINE_MATH_MISMATCH, field=f"line_items[{i}].amount",
                            message=f"{line.description}: {line.quantity} x {money(line.unit_price, inv.currency)} is {money(line.quantity * line.unit_price, inv.currency)}, but the line says {money(line.amount, inv.currency)}",
                            action="Ask the vendor for a corrected invoice; the amounts do not add up.",
                            evidence={"line": i, "expected": str(line.quantity * line.unit_price), "stated": str(line.amount)}))
        if item is None:
            unknown.append(line.description)
            continue
        totals[item.sku] += max(line.quantity, Decimal(0))
        lines_by_sku[item.sku].append(i)
        if (item.unit_price is not None and line.unit_price is not None and (inv.currency or HOME_CURRENCY) == HOME_CURRENCY
                and line.unit_price > item.unit_price * (1 + PRICE_VARIANCE_TOLERANCE)):
            pct = (line.unit_price / item.unit_price - 1) * 100
            out.append(Flag(code=F.PRICE_VARIANCE, field=f"line_items[{i}].unit_price",
                            message=f"{line.description} is billed at {money(line.unit_price)}, {pct:.0f}% above our catalog price of {money(item.unit_price)}" + (f" (marked '{line.note}')" if line.note else ""),
                            action="Confirm the higher price with whoever placed the order, or ask the vendor to bill at catalog price.",
                            evidence={"line": i, "sku": item.sku, "invoice_price": str(line.unit_price), "catalog_price": str(item.unit_price)}))
    if unknown and len(unknown) == len(inv.line_items):
        out.append(Flag(code=F.NO_CATALOG_ITEMS, field="line_items", message=f"None of the billed products are in our catalog ({', '.join(unknown)})",
                        action="Tell the vendor we have no record of buying these products.", evidence={"items": unknown}))
    elif unknown:
        out.append(Flag(code=F.UNKNOWN_ITEM, field="line_items", message=f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not in our catalog",
                        action=f"Check whether we ordered {', '.join(unknown)}: add it to the catalog if so, otherwise dispute that line with the vendor.",
                        evidence={"items": unknown}))
    short: list[tuple[str, Decimal, int]] = []
    for sku, qty in totals.items():
        item = ref.item(sku)
        if item.unit_price is None and qty > 0:  # listed but unpriced: a placeholder, not a product we buy
            out.append(Flag(code=F.OUT_OF_STOCK, field="line_items", message=f"{qty} {sku} billed, but our inventory lists {sku} with {item.stock} in stock and no price: it is not a product we buy",
                            action=f"Tell the vendor we do not buy {sku}.",
                            evidence={"sku": sku, "billed": str(qty), "stock": item.stock}))
        elif qty > item.stock:
            short.append((sku, qty, item.stock))
    if short:
        parts = [f"{qty} {sku}" + (f" (lines {', '.join(str(i + 1) for i in lines_by_sku[sku])})" if len(lines_by_sku[sku]) > 1 else "")
                 + f" against {stock} in stock" for sku, qty, stock in short]
        names = [sku for sku, _, _ in short]
        skus = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        out.append(Flag(code=F.QTY_EXCEEDS_STOCK, field="line_items", message="More units are billed than our inventory records hold: " + "; ".join(parts),
                        action=f"Check the {skus} {'quantity' if len(names) == 1 else 'quantities'} against the purchase order and with the warehouse before paying. If fewer were ordered or delivered, ask the vendor to correct the invoice.",
                        evidence={"short": [{"sku": sku, "billed": str(qty), "stock": stock, "lines": lines_by_sku[sku]} for sku, qty, stock in short]}))
    return out


def _arithmetic(inv: Invoice) -> tuple[Decimal, list[Flag]]:
    out = []
    computed = sum((l.quantity * l.unit_price for l in inv.line_items if l.unit_price is not None), Decimal(0)).quantize(CENT)
    if inv.subtotal is not None and inv.line_items and abs(computed - inv.subtotal) > CENT:
        out.append(Flag(code=F.SUBTOTAL_MISMATCH, field="subtotal", message=f"The lines add up to {money(computed, inv.currency)}, but the subtotal says {money(inv.subtotal, inv.currency)}",
                        action="Ask the vendor for a corrected invoice; the amounts do not add up.",
                        evidence={"computed": str(computed), "stated": str(inv.subtotal)}))
    if inv.tax_rate is not None and inv.subtotal is not None and inv.tax is not None:
        expected_tax = (inv.subtotal * inv.tax_rate).quantize(CENT)
        if abs(expected_tax - inv.tax) > CENT:
            out.append(Flag(code=F.TAX_MISMATCH, field="tax", message=f"Tax at {inv.tax_rate:.2%} of {money(inv.subtotal, inv.currency)} is {money(expected_tax, inv.currency)}, but the invoice charges {money(inv.tax, inv.currency)}",
                            action="Ask the vendor for a corrected invoice with the right tax.",
                            evidence={"expected": str(expected_tax), "stated": str(inv.tax)}))
    if computed > 0:
        if inv.shipping is not None and inv.shipping > computed * MAX_SHIPPING_SHARE:
            out.append(Flag(code=F.UNSUPPORTED_CHARGES, field="shipping", message=f"Shipping of {money(inv.shipping, inv.currency)} is more than {MAX_SHIPPING_SHARE:.0%} of the goods ({money(computed, inv.currency)})",
                            action="Ask the vendor to justify the shipping charge.",
                            evidence={"shipping": str(inv.shipping), "goods": str(computed)}))
        if inv.tax is not None and inv.tax > computed * MAX_TAX_RATE:
            out.append(Flag(code=F.UNSUPPORTED_CHARGES, field="tax", message=f"Tax of {money(inv.tax, inv.currency)} is more than {MAX_TAX_RATE:.0%} of the goods ({money(computed, inv.currency)})",
                            action="Ask the vendor to justify the tax charge.",
                            evidence={"tax": str(inv.tax), "goods": str(computed)}))
    if inv.total is not None:
        base = inv.subtotal if inv.subtotal is not None else computed
        expected = base + (inv.tax or 0) + (inv.shipping or 0)
        if (inv.line_items or inv.subtotal is not None) and abs(expected - inv.total) > CENT:
            gap = inv.total - expected
            out.append(Flag(code=F.TOTAL_MISMATCH, field="total",
                            message=f"The total is {money(inv.total, inv.currency)}, but subtotal, tax and shipping add up to {money(expected, inv.currency)} ({money(abs(gap), inv.currency)} {'too much' if gap > 0 else 'too little'})",
                            action="Ask the vendor for a corrected invoice; do not pay a total that does not add up.",
                            evidence={"expected": str(expected), "stated": str(inv.total)}))
        if inv.total <= 0:
            out.append(Flag(code=F.NEGATIVE_TOTAL, field="total", message=f"The total is {money(inv.total, inv.currency)}, which is not an amount we can pay",
                            action="Ask the vendor to resend a normal invoice; returns and credits belong on a credit memo, not as negative quantities.",
                            evidence={"total": str(inv.total)}))
    return computed, out


def _currency_and_terms(inv: Invoice) -> list[Flag]:
    out = []
    if inv.currency and inv.currency != HOME_CURRENCY:
        out.append(Flag(code=F.NON_USD_CURRENCY, field="currency", message=f"Billed in {inv.currency}, not dollars, so its prices could not be compared with our dollar catalog",
                        action=f"Convert {money(inv.total, inv.currency)} to dollars at today's rate and check the prices against our catalog, then approve or turn down the payment.",
                        evidence={"currency": inv.currency}))
    days = norm.net_days(inv.payment_terms)
    if days is not None and inv.invoice_date and inv.due_date:
        earliest = inv.invoice_date + timedelta(days=days)
        short_by = (earliest - inv.due_date).days
        if short_by > DUE_DATE_GRACE_DAYS:
            out.append(Flag(code=F.DUE_BEFORE_TERMS, field="due_date",
                            message=f"Due {inv.due_date:%b %-d, %Y}, but {inv.payment_terms} from the invoice date means {earliest:%b %-d, %Y} ({short_by} days earlier than agreed)",
                            action=f"Schedule payment for {earliest:%b %-d, %Y} as the terms allow, unless someone agreed to pay early.",
                            evidence={"due_date": str(inv.due_date), "terms_due": str(earliest), "days_early": short_by}))
    return out


def _fraud(text: str) -> list[Flag]:
    hits = {name: m.group(0) for name, pattern in _FRAUD_PATTERNS.items() if (m := re.search(pattern, text, re.I))}
    if len(hits) < FRAUD_SIGNAL_THRESHOLD and not hits.keys() & STRONG_FRAUD_SIGNALS:
        return []
    return [Flag(code=F.FRAUD_SIGNALS, field="notes", message="The invoice uses pressure tactics typical of invoice fraud: " + ", ".join(f"{k} ('{v}')" for k, v in hits.items()),
                 action="Treat it as possible fraud: do not pay it or reply to it. If it names a vendor we already use, check with them using the contact details in our own records; otherwise report it as fraud.",
                 evidence={"signals": hits})]


def _duplicates(inv: Invoice, vendor: VendorMatch, ledger: Ledger, trace_id: str, sha256: str | None) -> list[Flag]:
    vkey = vendor.vendor_id or norm.vendor_key(inv.vendor_name)
    sig = lines_signature(inv)
    total = str(inv.total) if inv.total is not None else None
    prior = ledger.prior_runs(trace_id, vkey, inv.invoice_number, str(inv.invoice_date) if inv.invoice_date else None,
                              total, sha256, sig, inv.currency)
    if not prior:
        return []
    p = prior[-1]
    paid = any(r["payment_status"] for r in prior)
    status = "already paid" if paid else {"held": "already held for review", "rejected": "already rejected"}.get(p["outcome"], p["outcome"])
    evidence = {"prior_trace_id": p["trace_id"], "prior_file": p["file"], "prior_outcome": p["outcome"], "prior_paid": paid}
    same_content = p["total"] == total and p["lines_sig"] == sig and p["currency"] == inv.currency
    if p["sha256"] == sha256 or (same_content and p["invoice_number"] == inv.invoice_number):
        return [Flag(code=F.DUPLICATE_INVOICE, field="invoice_number", message=f"This is another copy of {p['file']}, which was {status}",
                     action=f"Nothing to pay. File it with {p['file']}.", evidence=evidence)]
    if not p["vendor_key"]:
        return [Flag(code=F.POSSIBLE_DUPLICATE, field="invoice_number",
                     message=f"Same items and total as {p['file']}, whose vendor could not be read and which was {status}",
                     action=f"Check whether this and {p['file']} are the same invoice before paying either.", evidence=evidence)]
    if p["invoice_number"] != inv.invoice_number:
        what = "the same items and total" if same_content else "the same date and total"
        return [Flag(code=F.POSSIBLE_DUPLICATE, field="invoice_number",
                     message=f"Same vendor and {what} as {p['file']} ({p['invoice_number']}, {status}) under a different invoice number",
                     action=f"Confirm with whoever placed the order that this is a separate order from {p['invoice_number']}; if it is not, do not pay it.",
                     evidence=evidence)]
    delta = inv.total - Decimal(p["total"]) if inv.total is not None and p["total"] else None
    change = f"; the total changed from {money(p['total'], inv.currency)} to {money(inv.total, inv.currency)}" if delta else ""
    pay_delta = f"pay only the {money(delta, inv.currency)} difference" if paid and delta and delta > 0 else "decide which version is valid"
    return [Flag(code=F.REVISED_INVOICE, field="invoice_number",
                 message=f"This revises {p['file']} ({inv.invoice_number}), which was {status}{change}. Paying it in full would pay the original amount twice" if paid
                         else f"This revises {p['file']} ({inv.invoice_number}), which was {status}{change}",
                 action=f"Confirm the change with whoever placed the order, then {pay_delta}.", evidence={**evidence, "delta": str(delta) if delta is not None else None})]


def lines_signature(inv: Invoice) -> str | None:
    """Order-independent fingerprint of what was billed, so a resubmission with a new number and date still matches."""
    if not inv.line_items:
        return None
    import hashlib
    parts = sorted(f"{l.sku.lower()}|{l.quantity.normalize()}|{l.unit_price}" for l in inv.line_items)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]
