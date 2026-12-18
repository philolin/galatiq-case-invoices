"""The _Builder: collects field values with their confidence and every OCR repair on the way to an Invoice."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .. import normalize as norm
from ..domain import HOME_CURRENCY, Invoice, LineItem, LineKind
from .labels import _pick


@dataclass
class _Builder:
    """Collects field values with confidence and every OCR repair made on the way. Dates are kept as printed until
    the whole document is read, because the order of a date like 03/04/2026 is settled by the document as a whole."""

    base_confidence: float
    decimal_comma: bool = False
    inv: Invoice = field(default_factory=Invoice)
    raw_dates: dict[str, str] = field(default_factory=dict)

    def _ocr(self, name: str, raw: Any) -> tuple[str | None, float]:
        if raw is None:
            return None, 0.0
        s = str(raw)
        fixed = norm.ocr_value(name, s, self.inv.corrections)
        return fixed, (0.6 if fixed != s else self.base_confidence)

    def text(self, name: str, raw: Any, transform=lambda s: s.strip() or None) -> None:
        if raw is None or isinstance(raw, (dict, list)) or not str(raw).strip():
            return
        value = transform(str(raw))
        setattr(self.inv, name, value)
        self.inv.confidence[name] = self.base_confidence if value is not None else 0.0

    def date(self, name: str, raw: Any) -> None:
        if raw is None or not str(raw).strip():
            return
        raw, note = re.subn(r"\s*\(([^)]*)\)\s*$", "", str(raw).strip())[0], re.search(r"\(([^)]*)\)\s*$", str(raw))
        if note and self.inv.payment_terms is None and re.search(r"\bnet\s*\d", note.group(1), re.I):
            self.text("payment_terms", note.group(1), norm.payment_terms)
        fixed, conf = self._ocr(name, raw)
        assert fixed is not None, "a date that is present has a value"
        self.raw_dates[name] = fixed
        self.inv.confidence[name] = conf

    def amount(self, raw: Any) -> Decimal | None:
        if isinstance(raw, dict):
            raw = _pick(raw, ["amount", "value", "total"])
        return norm.money(raw, self.decimal_comma) if not isinstance(raw, (dict, list)) else None

    def money(self, name: str, raw: Any) -> None:
        if isinstance(raw, dict):
            raw = _pick(raw, ["amount", "value", "total"])
        if raw is None or isinstance(raw, (dict, list)) or not str(raw).strip():
            return
        fixed, conf = self._ocr(name, raw) if isinstance(raw, str) else (raw, self.base_confidence)
        value = norm.money(fixed, self.decimal_comma)
        if value is None:
            self.inv.unparsed[name] = str(raw).strip()
        setattr(self.inv, name, value)
        self.inv.confidence[name] = conf if value is not None else 0.0

    def add_charge(self, raw: Any) -> None:
        value = self.amount(raw)
        if value is not None:
            self.inv.shipping = (self.inv.shipping or Decimal(0)) + value

    def add_discount(self, raw: Any) -> None:
        value = self.amount(raw)
        if value is not None:
            self.inv.discount = (self.inv.discount or Decimal(0)) + abs(value)

    def line(
        self,
        description: Any,
        qty: Any,
        price: Any = None,
        amount: Any = None,
        note: Any = None,
        discount: Any = None,
        tax: Any = None,
    ) -> None:
        i = len(self.inv.line_items)
        desc = re.sub(r"\s+", " ", str(description or "").replace("**", "")).strip(" -•*")
        name, pack = norm.pack_size(desc)
        code, paren_note = norm.sku(name)
        kind = LineKind(norm.line_kind(desc))
        q_raw, p_raw, a_raw = (
            norm.ocr_value(f"line_items[{i}].{f}", v, self.inv.corrections) if isinstance(v, str) else v
            for f, v in (("quantity", qty), ("unit_price", price), ("amount", amount))
        )
        quantity = (
            norm.quantity(q_raw) if q_raw not in (None, "") else (Decimal(1) if kind is not LineKind.GOODS else None)
        )
        if not code or not re.search(r"[^\W\d_]", code):
            self.inv.unparsed[f"line_items[{i}].description"] = desc
            return
        if quantity is None:
            self.inv.unparsed[f"line_items[{i}].quantity"] = str(qty)
            return
        unit_price, line_amount = self.amount(p_raw), self.amount(a_raw)
        if unit_price is None and line_amount is not None and kind is not LineKind.GOODS:
            unit_price = line_amount / quantity if quantity else None
        if pack:
            self.inv.interpretations.append(
                f"'{desc}': {quantity} pack(s) of {pack} read as {quantity * pack} units"
                + (f" at {norm.money(unit_price / pack)} each" if unit_price is not None else "")
            )
            quantity, unit_price = quantity * pack, (unit_price / pack if unit_price is not None else None)
        self.inv.line_items.append(
            LineItem(
                description=desc,
                sku=code,
                quantity=quantity,
                unit_price=unit_price,
                amount=line_amount,
                note=(str(note).strip() if note else None) or paren_note,
                kind=kind,
                pack=pack,
                discount=self._line_discount(discount, quantity, unit_price, line_amount),
                tax=self.amount(tax),
            )
        )

    def _line_discount(
        self, raw: Any, quantity: Decimal, unit_price: Decimal | None, line_amount: Decimal | None
    ) -> Decimal | None:
        if raw is None or str(raw).strip() in ("", "0", "0.0", "0%", "-"):
            return None
        if isinstance(raw, dict):
            raw = f"{raw['percent']}%" if "percent" in raw else _pick(raw, ["amount", "value"])
        s = str(raw).strip()
        if s.endswith("%"):
            if unit_price is None:
                return None
            return (quantity * unit_price * Decimal(s.rstrip("%").strip()) / 100).quantize(Decimal("0.01"))
        value = self.amount(s)
        return abs(value) if value is not None else None

    def finish(self, text: str) -> Invoice:
        self._resolve_dates(text)
        if self.inv.line_items:
            self.inv.confidence["line_items"] = min(
                [self.base_confidence] + [0.6 for c in self.inv.corrections if c.field.startswith("line_items")]
            )
        if self.inv.currency is None:
            found = norm.currency(None, text)
            self.inv.currency = found or HOME_CURRENCY
            self.inv.confidence["currency"] = 0.8 if found else 0.5
        if self.decimal_comma:
            self.inv.interpretations.append(
                "Amounts are written with a decimal comma (1.234,56) and were read that way"
            )
        return self.inv

    def _resolve_dates(self, text: str) -> None:
        """Day-first or month-first: an unambiguous numeric date anywhere on the document settles it. Otherwise the
        order that makes the due date agree with the payment terms wins, and month-first (Acme is a US buyer) is the
        last resort. Every non-obvious choice is written down."""
        order = norm.date_order(
            list(self.raw_dates.values()) + re.findall(r"\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b", text)
        )
        ambiguous = [n for n, raw in self.raw_dates.items() if norm.is_ambiguous_date(raw)]
        if order is None and ambiguous:
            order = self._order_from_terms() or "mdy"
            how = (
                "matches the payment terms"
                if self._order_from_terms()
                else "is the US default; nothing on the invoice settles it"
            )
            reading = "month first" if order == "mdy" else "day first"
            self.inv.interpretations.append(
                f"Dates such as {self.raw_dates[ambiguous[0]]} were read {reading}, which {how}"
            )
        elif order == "dmy" and ambiguous:
            self.inv.interpretations.append(
                f"Dates such as {self.raw_dates[ambiguous[0]]} were read day first, as other dates on the invoice "
                "are written"
            )
        for name, raw in self.raw_dates.items():
            value = norm.parse_date(raw, order or "mdy")
            if value is None:
                self.inv.unparsed[name] = raw
                self.inv.confidence[name] = 0.0
            setattr(self.inv, name, value)

    def _order_from_terms(self) -> str | None:
        if "invoice_date" not in self.raw_dates or "due_date" not in self.raw_dates:
            return None
        terms = norm.payment_terms(self.inv.payment_terms)
        fits = []
        for order in ("mdy", "dmy"):
            issued, due = (
                norm.parse_date(self.raw_dates["invoice_date"], order),
                norm.parse_date(self.raw_dates["due_date"], order),
            )
            if issued and due:
                expected = norm.terms_due(issued, terms)
                if (expected is not None and abs((due - expected).days) <= 3) or (
                    expected is None and 0 <= (due - issued).days <= 120
                ):
                    fits.append(order)
        return fits[0] if len(fits) == 1 else None
