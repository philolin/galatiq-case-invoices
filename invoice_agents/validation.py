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
                     Flag, FlagCode as F, Invoice)
from .store import Ledger, Reference, VendorMatch

_FRAUD_PATTERNS = {
    "urgency": r"\burgent\b|\basap\b|\bimmediately\b|\bfinal notice\b",
    "penalty threat": r"avoid (?:late )?(?:fees|penalt)|legal action|service (?:will be )?suspended",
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
    flags += _vendor(inv, vendor)
    flags += _items(inv, ref)
    computed, math_flags = _arithmetic(inv)
    flags += math_flags
    flags += _currency_and_terms(inv)
    flags += _fraud(text)
    flags += _duplicates(inv, vendor, ledger, trace_id, sha256)
    explained = {part.split("[")[0] for f in flags if f.field for part in f.field.split(",")}
    low = sorted(k for k, c in inv.confidence.items() if k in KEY_FIELDS and 0 < c < 0.7 and k not in explained)
    if low:
        flags.append(Flag(code=F.LOW_CONFIDENCE, field=",".join(low), message=f"Low extraction confidence on {', '.join(low)}",
                          evidence={k: inv.confidence[k] for k in low}))
    return Validation(flags, vendor, computed, confidence(inv))


def confidence(inv: Invoice) -> float:
    return round(min(inv.confidence.get(k, 0.0) for k in KEY_FIELDS), 2)


def _required_fields(inv: Invoice) -> list[Flag]:
    out = []
    if not inv.vendor_name:
        out.append(Flag(code=F.MISSING_VENDOR, field="vendor_name", message="No vendor name on the invoice"))
    if not inv.invoice_number:
        out.append(Flag(code=F.MISSING_INVOICE_NUMBER, field="invoice_number", message="No invoice number"))
    if inv.total is None:
        out.append(Flag(code=F.MISSING_TOTAL, field="total", message="No invoice total"))
    if not inv.line_items:
        out.append(Flag(code=F.MISSING_LINE_ITEMS, field="line_items", message="No line items could be read, so nothing can be checked against inventory"))
    for name in ("invoice_date", "due_date"):
        if name in inv.unparsed:
            out.append(Flag(code=F.UNPARSEABLE_DATE, field=name, message=f"{name.replace('_', ' ').capitalize()} '{inv.unparsed[name]}' is not a calendar date",
                            evidence={"raw": inv.unparsed[name]}))
    if inv.due_date is None and "due_date" not in inv.unparsed:
        out.append(Flag(code=F.MISSING_DUE_DATE, field="due_date", message="No due date"))
    if not inv.payment_terms:
        out.append(Flag(code=F.MISSING_PAYMENT_TERMS, field="payment_terms", message="No payment terms; due-date check skipped"))
    return out


def _ocr(inv: Invoice) -> list[Flag]:
    if not inv.corrections:
        return []
    fields = sorted({c.field for c in inv.corrections})
    detail = "; ".join(f"{c.field}: '{c.raw}' read as '{c.corrected}'" for c in inv.corrections)
    return [Flag(code=F.OCR_CORRECTION, field=",".join(fields), message=f"OCR-style characters repaired ({detail})",
                 evidence={"corrections": [c.model_dump() for c in inv.corrections]})]


def _vendor(inv: Invoice, vendor: VendorMatch) -> list[Flag]:
    if not inv.vendor_name:
        return []
    if vendor.kind == "fuzzy":
        return [Flag(code=F.VENDOR_NAME_MISMATCH, field="vendor_name",
                     message=f"Vendor '{inv.vendor_name}' is not an exact match; closest approved vendor is '{vendor.name}' ({vendor.score:.0%} similar)",
                     evidence={"printed": inv.vendor_name, "candidate": vendor.name, "vendor_id": vendor.vendor_id, "similarity": round(vendor.score, 3)})]
    if vendor.kind == "none":
        return [Flag(code=F.UNKNOWN_VENDOR, field="vendor_name",
                     message=f"Vendor '{inv.vendor_name}' is not in the vendor master; a new vendor must be onboarded before payment",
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
                            message=f"{line.description}: quantity {line.quantity} is not positive", evidence={"line": i, "quantity": str(line.quantity)}))
        if line.unit_price is not None and line.amount is not None and abs(line.quantity * line.unit_price - line.amount) > CENT:
            out.append(Flag(code=F.LINE_MATH_MISMATCH, field=f"line_items[{i}].amount",
                            message=f"{line.description}: {line.quantity} x {line.unit_price} = {line.quantity * line.unit_price}, invoice says {line.amount}",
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
                            message=f"{line.description}: ${line.unit_price} is {pct:.0f}% over catalog ${item.unit_price}" + (f" ({line.note})" if line.note else ""),
                            evidence={"line": i, "sku": item.sku, "invoice_price": str(line.unit_price), "catalog_price": str(item.unit_price)}))
    if unknown:
        out.append(Flag(code=F.UNKNOWN_ITEM, field="line_items", message=f"Not in inventory: {', '.join(unknown)}", evidence={"items": unknown}))
    for sku, qty in totals.items():
        item = ref.item(sku)
        if item.stock == 0 and qty > 0:
            out.append(Flag(code=F.OUT_OF_STOCK, field="line_items", message=f"{sku}: {qty} billed, inventory shows 0 (out of stock or not a real product)",
                            evidence={"sku": sku, "billed": str(qty), "stock": 0}))
        elif qty > item.stock:
            split = f" across lines {', '.join(str(i + 1) for i in lines_by_sku[sku])}" if len(lines_by_sku[sku]) > 1 else ""
            out.append(Flag(code=F.QTY_EXCEEDS_STOCK, field="line_items", message=f"{sku}: {qty} billed{split}, only {item.stock} in stock",
                            evidence={"sku": sku, "billed": str(qty), "stock": item.stock, "lines": lines_by_sku[sku]}))
    return out


def _arithmetic(inv: Invoice) -> tuple[Decimal, list[Flag]]:
    out = []
    computed = sum((l.quantity * l.unit_price for l in inv.line_items if l.unit_price is not None), Decimal(0)).quantize(CENT)
    if inv.subtotal is not None and inv.line_items and abs(computed - inv.subtotal) > CENT:
        out.append(Flag(code=F.SUBTOTAL_MISMATCH, field="subtotal", message=f"Lines add up to {computed}, subtotal says {inv.subtotal}",
                        evidence={"computed": str(computed), "stated": str(inv.subtotal)}))
    if inv.tax_rate is not None and inv.subtotal is not None and inv.tax is not None:
        expected_tax = (inv.subtotal * inv.tax_rate).quantize(CENT)
        if abs(expected_tax - inv.tax) > CENT:
            out.append(Flag(code=F.TAX_MISMATCH, field="tax", message=f"{inv.tax_rate:.2%} of {inv.subtotal} is {expected_tax}, tax line says {inv.tax}",
                            evidence={"expected": str(expected_tax), "stated": str(inv.tax)}))
    if computed > 0:
        if inv.shipping is not None and inv.shipping > computed * MAX_SHIPPING_SHARE:
            out.append(Flag(code=F.UNSUPPORTED_CHARGES, field="shipping", message=f"Shipping {inv.shipping} is over {MAX_SHIPPING_SHARE:.0%} of the goods ({computed})",
                            evidence={"shipping": str(inv.shipping), "goods": str(computed)}))
        if inv.tax is not None and inv.tax > computed * MAX_TAX_RATE:
            out.append(Flag(code=F.UNSUPPORTED_CHARGES, field="tax", message=f"Tax {inv.tax} is over {MAX_TAX_RATE:.0%} of the goods ({computed})",
                            evidence={"tax": str(inv.tax), "goods": str(computed)}))
    if inv.total is not None:
        base = inv.subtotal if inv.subtotal is not None else computed
        expected = base + (inv.tax or 0) + (inv.shipping or 0)
        if (inv.line_items or inv.subtotal is not None) and abs(expected - inv.total) > CENT:
            out.append(Flag(code=F.TOTAL_MISMATCH, field="total", message=f"Subtotal + tax + shipping = {expected}, total says {inv.total}",
                            evidence={"expected": str(expected), "stated": str(inv.total)}))
        if inv.total <= 0:
            out.append(Flag(code=F.NEGATIVE_TOTAL, field="total", message=f"Total {inv.total} is not a payable amount (credit memo?)",
                            evidence={"total": str(inv.total)}))
    return computed, out


def _currency_and_terms(inv: Invoice) -> list[Flag]:
    out = []
    if inv.currency and inv.currency != HOME_CURRENCY:
        out.append(Flag(code=F.NON_USD_CURRENCY, field="currency", message=f"Billed in {inv.currency}; no FX rate offline, so price checks are skipped and treasury must review",
                        evidence={"currency": inv.currency}))
    days = norm.net_days(inv.payment_terms)
    if days is not None and inv.invoice_date and inv.due_date:
        earliest = inv.invoice_date + timedelta(days=days)
        short_by = (earliest - inv.due_date).days
        if short_by > DUE_DATE_GRACE_DAYS:
            out.append(Flag(code=F.DUE_BEFORE_TERMS, field="due_date",
                            message=f"Due {inv.due_date} but {inv.payment_terms} from {inv.invoice_date} means {earliest} ({short_by} days early)",
                            evidence={"due_date": str(inv.due_date), "terms_due": str(earliest), "days_early": short_by}))
    return out


def _fraud(text: str) -> list[Flag]:
    hits = {name: m.group(0) for name, pattern in _FRAUD_PATTERNS.items() if (m := re.search(pattern, text, re.I))}
    if len(hits) < FRAUD_SIGNAL_THRESHOLD and not hits.keys() & STRONG_FRAUD_SIGNALS:
        return []
    return [Flag(code=F.FRAUD_SIGNALS, field="notes", message="Pressure tactics typical of invoice fraud: " + ", ".join(f"{k} ('{v}')" for k, v in hits.items()),
                 evidence={"signals": hits})]


def _duplicates(inv: Invoice, vendor: VendorMatch, ledger: Ledger, trace_id: str, sha256: str | None) -> list[Flag]:
    vkey = vendor.vendor_id or norm.vendor_key(inv.vendor_name)
    prior = ledger.prior_runs(trace_id, vkey, inv.invoice_number, str(inv.invoice_date) if inv.invoice_date else None,
                              str(inv.total) if inv.total is not None else None, sha256, lines_signature(inv), inv.currency)
    if not prior:
        return []
    p = prior[-1]
    same_bytes = p["sha256"] == sha256
    paid = any(r["payment_status"] for r in prior)
    how = ("identical file" if same_bytes else "same vendor and invoice number" if p["invoice_number"] == inv.invoice_number
           else "same vendor, date and total" if p["invoice_date"] == (str(inv.invoice_date) if inv.invoice_date else None)
           else "same vendor, line items and total")
    delta = ""
    if p["total"] and inv.total is not None and Decimal(p["total"]) != inv.total:
        delta = f"; total changed {Decimal(p['total'])} -> {inv.total} ({inv.total - Decimal(p['total']):+})"
    return [Flag(code=F.DUPLICATE_INVOICE, field="invoice_number",
                 message=f"Matches {p['file']} ({how}), which was {'PAID' if paid else p['outcome']}{delta}",
                 evidence={"prior_trace_id": p["trace_id"], "prior_file": p["file"], "prior_outcome": p["outcome"], "prior_paid": paid, "match": how})]


def lines_signature(inv: Invoice) -> str | None:
    """Order-independent fingerprint of what was billed, so a resubmission with a new number and date still matches."""
    if not inv.line_items:
        return None
    import hashlib
    parts = sorted(f"{l.sku.lower()}|{l.quantity.normalize()}|{l.unit_price}" for l in inv.line_items)
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]
