"""Structured formats: JSON, CSV and XML invoices mapped onto an Invoice."""

from __future__ import annotations

import json
import re
from typing import Any

from .. import normalize as norm
from ..domain import Invoice
from .builder import _Builder
from .document import Document, UnreadableDocument
from .labels import _canon, _pick
from .text import _read_rows

_KEYS = {
    "invoice_number": [
        "invoice_number",
        "invoice_no",
        "invoice_num",
        "invoice_id",
        "invoice",
        "number",
        "inv_no",
        "id",
        "document_number",
        "doc_number",
        "reference",
        "ref",
        "bill_no",
        "bill_number",
        "invoice_ref",
        "doc_no",
        "document_no",
    ],
    "revision": ["revision", "rev", "version"],
    "vendor": [
        "vendor",
        "vendor_name",
        "supplier",
        "supplier_name",
        "seller",
        "from",
        "payee_name",
        "issuer",
        "sold_by",
        "company",
    ],
    "invoice_date": [
        "date",
        "invoice_date",
        "issue_date",
        "issued",
        "inv_date",
        "issued_on",
        "date_issued",
        "billing_date",
    ],
    "due_date": ["due_date", "due", "payment_due", "due_by", "pay_by", "payment_due_date"],
    "line_items": ["line_items", "items", "lines", "line_item", "products", "entries", "details"],
    "subtotal": ["subtotal", "sub_total", "net", "net_amount", "net_total", "merchandise_total", "goods_total"],
    "tax_rate": ["tax_rate", "vat_rate", "tax_percent", "tax_rate_percent", "rate_percent"],
    "tax": ["tax_amount", "tax", "vat", "sales_tax", "tax_total", "vat_amount", "total_tax"],
    "shipping": [
        "shipping",
        "freight",
        "delivery",
        "handling",
        "shipping_amount",
        "fees",
        "charges",
        "extras",
        "additional_charges",
        "other_charges",
        "surcharges",
    ],
    "discount": ["discount", "invoice_discount", "discount_amount", "discount_total"],
    "total": [
        "total",
        "total_amount",
        "amount_due",
        "grand_total",
        "total_due",
        "balance_due",
        "gross",
        "gross_amount",
        "total_payable",
        "invoice_total",
        "balance",
    ],
    "currency": ["currency", "currency_code", "ccy"],
    "payment_terms": ["payment_terms", "terms", "terms_text", "payment_terms_text"],
    "notes": ["notes", "note", "memo", "remarks", "comments", "message"],
    "document_type": ["document_type", "doc_type", "type", "kind"],
    "amount_in_words": ["amount_in_words", "total_in_words", "in_words", "amount_words"],
    "payee": [
        "payee",
        "payee_name",
        "payable_to",
        "pay_to",
        "remit_to",
        "remit_payment_to",
        "beneficiary",
        "make_checks_payable_to",
        "remittance_name",
        "account_holder",
        "account_holder_name",
        "account_name",
        "beneficiary_name",
        "bank_account_name",
    ],
}


_ITEM_KEYS = {
    "description": [
        "item",
        "name",
        "description",
        "desc",
        "sku",
        "product",
        "part",
        "product_code",
        "item_code",
        "code",
        "article",
        "part_number",
        "product_name",
        "item_name",
        "product_description",
        "item_description",
    ],
    "quantity": ["quantity", "qty", "units", "count"],
    "unit_price": ["unit_price", "price", "rate", "unit_cost", "price_each"],
    "amount": ["amount", "line_total", "total", "extended", "ext", "net", "line_amount", "net_amount"],
    "note": ["note", "notes", "comment"],
    "discount": ["discount", "discount_amount", "disc", "discount_percent", "discount_pct"],
    "tax": ["tax", "line_tax", "tax_amount", "vat"],
}


def _flatten(d: dict, depth: int = 2) -> dict:
    """Lift keys out of nested sections ({"amounts": {"gross": ...}}) without overwriting keys already present.
    Party blocks stay nested because their 'name' and 'address' would collide."""
    out = dict(d)
    for key, value in d.items():
        if isinstance(value, dict) and _canon(key) not in _KEYS["vendor"] + [
            "buyer",
            "bill_to",
            "customer",
            "ship_to",
            "tax",
            "discount",
        ]:
            inner = _flatten(value, depth - 1) if depth > 1 else value
            for k, v in inner.items():
                out.setdefault(k, v)
    return out


def _from_mapping(d: dict, items: list[dict], text: str, confidence: float, decimal_comma: bool = False) -> Invoice:
    d = _flatten(d)
    b = _Builder(confidence, decimal_comma)
    b.text("invoice_number", _pick(d, _KEYS["invoice_number"], scalar=True), norm.invoice_number)
    b.text("revision", _pick(d, _KEYS["revision"]))
    vendor = _pick(d, _KEYS["vendor"])
    if isinstance(vendor, dict):
        b.text("vendor_name", _pick(vendor, ["name", "legal_name", "company", "company_name", "display_name"]))
        b.text("vendor_address", vendor.get("address") if isinstance(vendor.get("address"), str) else None)
    else:
        b.text("vendor_name", vendor)
    b.date("invoice_date", _pick(d, _KEYS["invoice_date"]))
    b.date("due_date", _pick(d, _KEYS["due_date"]))
    b.text("payment_terms", _pick(d, _KEYS["payment_terms"]), norm.payment_terms)
    for item in items:
        values = [
            _pick(item, _ITEM_KEYS[k])
            for k in ("description", "quantity", "unit_price", "amount", "note", "discount", "tax")
        ]
        pct = _pick(item, ["discount_percent", "discount_pct", "discount_rate"])
        if pct is not None and not str(pct).strip().endswith("%"):
            values[5] = f"{pct}%"
        b.line(*values)
    for name in ("subtotal", "tax", "total"):
        b.money(name, _pick(d, _KEYS[name]))
    tax = _pick(d, ["tax", "vat"])
    rate = _pick(tax, ["rate_percent", "percent"]) if isinstance(tax, dict) else None
    b.inv.tax_rate = norm.rate(f"{rate}%") if rate is not None else norm.rate(_pick(d, _KEYS["tax_rate"]))
    for charge in _as_list(_pick(d, _KEYS["shipping"])):
        b.add_charge(charge)
    for discount in _as_list(_pick(d, _KEYS["discount"])):
        b.add_discount(discount)
    b.text("currency", _pick(d, _KEYS["currency"]), lambda s: norm.currency(s))
    b.text("notes", _pick(d, _KEYS["notes"]))
    b.text("amount_in_words", _pick(d, _KEYS["amount_in_words"]))
    payee = _pick(d, _KEYS["payee"])
    b.text("payee", _pick(payee, ["name"]) if isinstance(payee, dict) else payee)
    doc_type = _pick(d, _KEYS["document_type"])
    if isinstance(doc_type, str) and re.search(r"credit", doc_type, re.I):
        b.inv.document_type = "credit_memo"
    return b.finish(text)


def _as_list(v: Any) -> list:
    if v is None:
        return []
    if isinstance(v, list):
        return [x.get("amount", x.get("value")) if isinstance(x, dict) else x for x in v]
    return [v]


def _json_invoices(data: Any) -> list[dict]:
    if isinstance(data, dict):
        inner = _pick(data, ["invoices", "documents"])
        if isinstance(inner, list) and inner and all(isinstance(x, dict) for x in inner):
            return inner
        return [data]
    if isinstance(data, list) and data and all(isinstance(x, dict) for x in data):
        return data
    raise UnreadableDocument("JSON is not an invoice object")


def parse_json(doc: Document) -> list[Invoice]:
    out = []
    for d in _json_invoices(doc.data):
        flat = _flatten(d)
        items = _pick(flat, _KEYS["line_items"]) or []
        out.append(_from_mapping(d, [i for i in items if isinstance(i, dict)], json.dumps(d), 1.0))
    return out


def parse_csv(doc: Document) -> Invoice:
    rows = [[c.strip() for c in r] for r in doc.data if any(c.strip() for c in r)]
    if not rows:
        raise UnreadableDocument("CSV has no rows")
    if [_canon(c) for c in rows[0][:2]] == [
        "field",
        "value",
    ]:  # key/value layout, items repeat as item/quantity/unit_price
        d: dict[str, Any] = {}
        items: list[dict] = []
        item_fields = {k for name in ("quantity", "unit_price", "note", "discount") for k in _ITEM_KEYS[name]} | {
            "amount",
            "line_total",
            "line_amount",
            "extended",
            "line_tax",
        }
        for row in rows[1:]:
            key, value = _canon(row[0]), (row[1] if len(row) > 1 else "")
            if key in _ITEM_KEYS["description"]:
                items.append({"item": value})
            elif items and key in item_fields and key not in items[-1]:
                items[-1][key] = value
            else:
                d.setdefault(key, value)
        return _from_mapping(d, items, doc.text, 1.0, norm.uses_decimal_comma(doc.text))
    return _read_rows(rows, doc.text, 1.0)


def parse_xml(doc: Document) -> Invoice:
    root = doc.data
    d: dict[str, Any] = {}
    items: list[dict] = []
    charges: list[str] = []
    item_tags = {"item", "line", "line_item", "lineitem"}
    for el in root.iter():
        tag = _canon(el.tag.split("}")[-1])
        if tag in item_tags and len(el):
            items.append({_canon(c.tag): (c.text or "") for c in el})
        elif tag in ("charge", "fee", "surcharge") and (el.text or "").strip():
            charges.append(el.text)
        elif not len(el) and el.text and el.text.strip() and tag not in d:
            d[tag] = el.text
    item_fields = {k for it in items for k in it}
    d = {k: v for k, v in d.items() if k not in item_fields}
    if charges:
        d["shipping"] = charges
    if "type" in root.attrib:
        d.setdefault("document_type", root.attrib["type"])
    return _from_mapping(d, items, doc.text, 1.0, norm.uses_decimal_comma(doc.text))
