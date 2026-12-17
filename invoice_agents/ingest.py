"""Ingestion: file bytes -> Document -> Invoice.

Structured formats (JSON, CSV, XML) are parsed by code. Free text and PDF text go through a
label-driven parser; extraction.py can add an LLM pass on top and reconciles the two.
"""
from __future__ import annotations

import csv
import difflib
import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import normalize as norm
from .domain import HOME_CURRENCY, Invoice, LineItem


class UnreadableDocument(Exception):
    """The file exists but yields no text or structure we can read."""


@dataclass(frozen=True)
class Document:
    path: Path
    kind: str  # json | csv | xml | text | pdf
    sha256: str
    text: str
    data: Any = None


def read_document(path: Path) -> Document:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not raw.strip():
        raise UnreadableDocument("file is empty")
    suffix = path.suffix.lower()
    if suffix == ".pdf" or raw.startswith(b"%PDF"):
        return Document(path, "pdf", digest, _pdf_text(raw))
    text = raw.decode("utf-8-sig", errors="replace")
    if suffix == ".json":
        try:
            return Document(path, "json", digest, text, json.loads(text))
        except json.JSONDecodeError as e:
            raise UnreadableDocument(f"invalid JSON: {e}") from e
    if suffix == ".xml" or text.lstrip().startswith("<?xml"):
        try:
            return Document(path, "xml", digest, text, ET.fromstring(text))
        except ET.ParseError as e:
            raise UnreadableDocument(f"invalid XML: {e}") from e
    if suffix == ".csv":
        return Document(path, "csv", digest, text, list(csv.reader(io.StringIO(text))))
    if "\x00" in text:
        raise UnreadableDocument("binary content in a text file")
    return Document(path, "text", digest, text)


def _pdf_text(raw: bytes) -> str:
    import pypdf  # chosen by experiments/pdf_libs.py

    try:
        reader = pypdf.PdfReader(io.BytesIO(raw))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as e:  # pypdf raises many types for corrupt files
        raise UnreadableDocument(f"PDF could not be parsed: {e}") from e
    if not text.strip():
        raise UnreadableDocument("PDF has no text layer (scanned image; OCR is out of scope offline)")
    return text


@dataclass
class _Builder:
    """Collects field values with confidence and every OCR repair made on the way."""
    base_confidence: float
    inv: Invoice = field(default_factory=Invoice)

    def _ocr(self, name: str, raw: Any) -> tuple[str | None, float]:
        if raw is None:
            return None, 0.0
        s = str(raw)
        fixed = norm.ocr_value(name, s, self.inv.corrections)
        return fixed, (0.6 if fixed != s else self.base_confidence)

    def text(self, name: str, raw: Any, transform=lambda s: s.strip() or None) -> None:
        if raw is None or not str(raw).strip():
            return
        value = transform(str(raw))
        setattr(self.inv, name, value)
        self.inv.confidence[name] = self.base_confidence if value is not None else 0.0

    def date(self, name: str, raw: Any) -> None:
        if raw is None or not str(raw).strip():
            return
        fixed, conf = self._ocr(name, raw)
        value = norm.parse_date(fixed)
        if value is None:
            self.inv.unparsed[name] = str(raw).strip()
            conf = 0.0
        setattr(self.inv, name, value)
        self.inv.confidence[name] = conf

    def money(self, name: str, raw: Any) -> None:
        if raw is None or not str(raw).strip():
            return
        fixed, conf = self._ocr(name, raw) if isinstance(raw, str) else (raw, self.base_confidence)
        value = norm.money(fixed)
        if value is None:
            self.inv.unparsed[name] = str(raw).strip()
        setattr(self.inv, name, value)
        self.inv.confidence[name] = conf if value is not None else 0.0

    def line(self, description: Any, qty: Any, price: Any = None, amount: Any = None, note: Any = None) -> None:
        i = len(self.inv.line_items)
        desc = str(description or "").strip()
        sku, paren_note = norm.sku(desc)
        q_raw = norm.ocr_value(f"line_items[{i}].quantity", str(qty), self.inv.corrections) if isinstance(qty, str) else qty
        p_raw = norm.ocr_value(f"line_items[{i}].unit_price", price, self.inv.corrections) if isinstance(price, str) else price
        a_raw = norm.ocr_value(f"line_items[{i}].amount", amount, self.inv.corrections) if isinstance(amount, str) else amount
        quantity = norm.quantity(q_raw)
        if not sku:
            self.inv.unparsed[f"line_items[{i}].description"] = desc
            return
        if quantity is None:
            self.inv.unparsed[f"line_items[{i}].quantity"] = str(qty)
            return
        self.inv.line_items.append(LineItem(
            description=desc, sku=sku, quantity=quantity, unit_price=norm.money(p_raw), amount=norm.money(a_raw),
            note=(str(note).strip() if note else None) or paren_note))

    def finish(self) -> Invoice:
        if self.inv.line_items:
            self.inv.confidence["line_items"] = min(
                [self.base_confidence] + [0.6 for c in self.inv.corrections if c.field.startswith("line_items")])
        return self.inv


# --- structured formats -------------------------------------------------------------------------

_KEYS = {
    "invoice_number": ["invoice_number", "invoice_no", "invoice_num", "invoice_id", "invoice", "number", "inv_no"],
    "revision": ["revision", "rev", "version"],
    "vendor": ["vendor", "vendor_name", "supplier", "seller", "from", "payee"],
    "invoice_date": ["date", "invoice_date", "issue_date", "issued", "inv_date", "issued_on"],
    "due_date": ["due_date", "due", "payment_due", "due_by"],
    "line_items": ["line_items", "items", "lines", "line_item"],
    "subtotal": ["subtotal", "sub_total", "net", "net_amount", "net_total"],
    "tax_rate": ["tax_rate", "vat_rate"],
    "tax": ["tax_amount", "tax", "vat", "sales_tax"],
    "shipping": ["shipping", "freight", "delivery"],
    "total": ["total", "total_amount", "amount_due", "grand_total", "total_due", "balance_due", "gross", "gross_amount"],
    "currency": ["currency", "currency_code", "ccy"],
    "payment_terms": ["payment_terms", "terms"],
    "notes": ["notes", "note", "memo"],
}
_ITEM_KEYS = {
    "description": ["item", "name", "description", "sku", "product", "part"],
    "quantity": ["quantity", "qty", "units"],
    "unit_price": ["unit_price", "price", "rate", "unit_cost"],
    "amount": ["amount", "line_total", "total", "extended", "ext"],
    "note": ["note", "notes", "comment"],
}


def _canon(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")


def _pick(d: dict, names: list[str]) -> Any:
    lowered = {_canon(k): v for k, v in d.items()}
    for n in names:
        if n in lowered:
            return lowered[n]
    return None


def _flatten(d: dict) -> dict:
    """Lift keys out of nested sections ({"amounts": {"gross": ...}}) without overwriting top-level keys.
    The vendor block stays nested because its 'name' would collide."""
    out = dict(d)
    for key, value in d.items():
        if isinstance(value, dict) and _canon(key) not in _KEYS["vendor"]:
            for k, v in value.items():
                out.setdefault(k, v)
    return out


def _from_mapping(d: dict, items: list[dict], text: str, confidence: float) -> Invoice:
    d = _flatten(d)
    b = _Builder(confidence)
    b.text("invoice_number", _pick(d, _KEYS["invoice_number"]), norm.invoice_number)
    b.text("revision", _pick(d, _KEYS["revision"]))
    vendor = _pick(d, _KEYS["vendor"])
    if isinstance(vendor, dict):
        b.text("vendor_name", _pick(vendor, ["name", "legal_name", "company", "company_name", "display_name"]))
        b.text("vendor_address", vendor.get("address"))
    else:
        b.text("vendor_name", vendor)
    b.date("invoice_date", _pick(d, _KEYS["invoice_date"]))
    b.date("due_date", _pick(d, _KEYS["due_date"]))
    for item in items:
        b.line(*(_pick(item, _ITEM_KEYS[k]) for k in ("description", "quantity", "unit_price", "amount", "note")))
    for name in ("subtotal", "tax", "shipping", "total"):
        b.money(name, _pick(d, _KEYS[name]))
    tax_rate = norm.rate(_pick(d, _KEYS["tax_rate"]))
    b.inv.tax_rate = tax_rate
    b.text("currency", _pick(d, _KEYS["currency"]), lambda s: norm.currency(s))
    _default_currency(b, text)
    b.text("payment_terms", _pick(d, _KEYS["payment_terms"]), norm.payment_terms)
    b.text("notes", _pick(d, _KEYS["notes"]))
    return b.finish()


def parse_json(doc: Document) -> Invoice:
    d = doc.data
    if isinstance(d, list) and d and isinstance(d[0], dict):
        d = d[0]
    if not isinstance(d, dict):
        raise UnreadableDocument("JSON is not an invoice object")
    items = _pick(d, _KEYS["line_items"]) or []
    return _from_mapping(d, [i for i in items if isinstance(i, dict)], doc.text, 1.0)


def parse_csv(doc: Document) -> Invoice:
    rows = [r for r in doc.data if any(c.strip() for c in r)]
    if not rows:
        raise UnreadableDocument("CSV has no rows")
    header = [_canon(c) for c in rows[0]]
    if header[:2] == ["field", "value"]:  # key/value layout, items repeat as item/quantity/unit_price
        d: dict[str, Any] = {}
        items: list[dict] = []
        for row in rows[1:]:
            key, value = _canon(row[0]), (row[1] if len(row) > 1 else "")
            if key in _ITEM_KEYS["description"]:
                items.append({"item": value})
            elif items and key in _ITEM_KEYS["quantity"] + _ITEM_KEYS["unit_price"] + ["amount", "line_total", "note"] and key not in d:
                items[-1][key] = value
            else:
                d[key] = value
        return _from_mapping(d, items, doc.text, 1.0)
    # tabular layout: one row per line item, header fields repeated, totals in trailing label rows
    d = {}
    items = []
    for row in rows[1:]:
        cells = dict(zip(header, row))
        label_cells = [c for c in row if c.strip().endswith(":")]
        if label_cells:
            label = label_cells[0]
            idx = row.index(label)
            value = next((c for c in row[idx + 1:] if c.strip()), "")
            key = _canon(re.sub(r"\(.*\)", "", label))
            m = re.search(r"\(([\d.]+%)\)", label)
            if key.startswith("tax"):
                d["tax"] = value
                if m:
                    d["tax_rate"] = m.group(1)
            else:
                d[key] = value
            continue
        for k, v in cells.items():
            if k in sum((_KEYS[n] for n in _KEYS if n != "line_items"), []) and v.strip() and k not in d:
                d[k] = v
        items.append(cells)
    return _from_mapping(d, items, doc.text, 1.0)


def parse_xml(doc: Document) -> Invoice:
    root = doc.data
    d: dict[str, Any] = {}
    items: list[dict] = []
    item_tags = {"item", "line", "line_item", "lineitem"}
    for el in root.iter():
        tag = _canon(el.tag)
        if tag in item_tags and len(el):
            items.append({_canon(c.tag): (c.text or "") for c in el})
        elif not len(el) and el.text and el.text.strip() and tag not in d:
            d[tag] = el.text
    item_fields = {k for it in items for k in it}
    d = {k: v for k, v in d.items() if k not in item_fields}
    return _from_mapping(d, items, doc.text, 1.0)


# --- free text and PDF text ---------------------------------------------------------------------

_LABELS = {
    "invoice_number": ["invoice number", "invoice no", "invoice num", "inv no", "inv", "invoice", "inv #", "invoice #", "invoice id"],
    "vendor_name": ["vendor", "vndr", "supplier", "from", "bill from", "seller", "vendor name"],
    "invoice_date": ["date", "dt", "invoice date", "issue date", "inv date", "date issued", "issued", "issued on"],
    "due_date": ["due date", "due dt", "due", "payment due", "due by", "pay by"],
    "payment_terms": ["payment terms", "pymnt terms", "terms", "pmt terms", "pay terms"],
    "total": ["total", "total amount", "amt", "amount", "grand total", "amount due", "total due", "balance due", "invoice total"],
    "subtotal": ["subtotal", "sub total", "sub-total", "net", "net amount", "net total"],
    "tax": ["tax", "sales tax", "vat", "gst"],
    "shipping": ["shipping", "freight", "delivery", "s&h", "shipping & handling"],
    "currency": ["currency"],
    "notes": ["notes", "note", "memo"],
}
_LABEL_INDEX = {label: name for name, labels in _LABELS.items() for label in labels}
_KNOWN_LABEL_RE = r"(?:invoice(?: number| no\.?| #)?|vendor|date|due(?: date)?|terms|payment terms|currency)"
_SEGMENT_SPLIT = re.compile(rf"\s{{2,}}(?={_KNOWN_LABEL_RE}\s*:)", re.I)
_LABEL_VALUE = re.compile(r"^\s*(?P<label>[A-Za-z][A-Za-z .#&\-]{0,28}?)\s*(?P<paren>\([^)]*\))?\s*:\s*(?P<value>.*\S)\s*$")
_LEADER_VALUE = re.compile(r"^\s*(?P<label>[A-Za-z][A-Za-z .#&\-]{0,28}?)\s*(?P<paren>\([^)]*\))?\s*\.{3,}\s*(?P<value>.*\S)\s*$")
_SPACED_VALUE = re.compile(r"^\s*(?P<label>[A-Za-z][A-Za-z #&\-]{0,28}?)\s*(?P<paren>\([^)]*\))?\s{2,}(?P<value>\S.*?)\s*$")

_NUM = r"(?:[A-Z]{3}\s?)?[$€£]?\s?[\d,]*[\dOolI][\d,.OolI]*"
_ITEM_PATTERNS = [
    re.compile(rf"^\s*[-•*]?\s*(?P<desc>[A-Za-z][\w ()\-./&]*?)\s+qty:?\s*(?P<qty>-?[\d,]+)\s+(?:unit\s*price:?\s*|@\s*)(?P<price>{_NUM})(?:\s*(?:ea|each))?\s*$", re.I),
    re.compile(rf"^\s*[-•*]?\s*(?P<desc>[A-Za-z][\w ()\-./&]*?)\s+[x×](?P<qty>\d+)\s+(?P<price>{_NUM})(?:\s*(?:ea|each))?\s*$", re.I),
    re.compile(rf"^\s*[-•*]?\s*(?P<desc>[A-Za-z][\w ()\-./&]*?)\s+(?P<qty>-?\d+)\s+(?P<price>{_NUM})(?:\s+(?P<amount>{_NUM}))?(?:\s+(?P<note>[A-Za-z][\w .\-]*))?\s*$"),
    # quantity first: '10  WidgetA - backorder  250.00  2,500.00' and '3 x WidgetA @ $250.00 = $750.00'
    re.compile(rf"^\s*[-•*]?\s*(?P<qty>-?\d+)\s+(?P<desc>[A-Za-z][\w ()\-–./&]*?)\s+(?P<price>{_NUM})\s+(?P<amount>{_NUM})\s*$"),
    re.compile(rf"^\s*[-•*]?\s*(?P<qty>-?\d+)\s*[x×]\s*(?P<desc>[A-Za-z][\w\-./&]*?)\s*@\s*(?P<price>{_NUM})(?:\s*(?:ea|each))?(?:\s*=\s*(?P<amount>{_NUM}))?(?:\s*\((?P<note>[^)]*)\))?\s*$"),
]


def _label_name(label: str) -> str | None:
    key = re.sub(r"\(.*?\)", "", label.lower())
    key = re.sub(r"[^a-z#& ]", "", key).strip()
    key = re.sub(r"\s+", " ", key)
    if key in _LABEL_INDEX:
        return _LABEL_INDEX[key]
    if key.startswith(("tax", "sales tax", "vat")):
        return "tax"
    close = difflib.get_close_matches(key, _LABEL_INDEX, n=1, cutoff=0.8)
    return _LABEL_INDEX[close[0]] if close else None


def parse_text(doc: Document) -> Invoice:
    b = _Builder(0.9)
    seen: set[str] = set()
    text = doc.text
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        m = re.match(r"^\s*invoice\s*#\s*(\S+)\s*$", line, re.I)
        if m and "invoice_number" not in seen:
            b.text("invoice_number", m.group(1), norm.invoice_number)
            seen.add("invoice_number")
            continue
        item = _match_item(line)
        if item:
            b.line(item["desc"], item["qty"], item.get("price"), item.get("amount"), item.get("note"))
            continue
        for segment in _SEGMENT_SPLIT.split(line):
            lv = _LABEL_VALUE.match(segment) or _LEADER_VALUE.match(segment) or _SPACED_VALUE.match(segment)
            if not lv:
                continue
            name = _label_name(lv.group("label"))
            value = lv.group("value").strip()
            if name is None:
                continue
            if name == "vendor_name" and ("@" in value or not re.search(r"[A-Za-z]", value)):
                continue  # an email header "From:" is not the vendor
            if name == "invoice_number" and not re.search(r"\d", value):
                continue
            if name == "tax":
                pct = re.search(r"([\d.]+)\s*%", (lv.group("paren") or "") + lv.group("label"))
                if pct:
                    b.inv.tax_rate = norm.rate(pct.group(1) + "%")
            _assign_text_field(b, name, value, seen)
    if b.inv.payment_terms is None and (m := re.search(r"\bnet\s?(\d{1,3})\b", text, re.I)):
        b.text("payment_terms", m.group(0), norm.payment_terms)
    _default_currency(b, text)
    return b.finish()


def _default_currency(b: _Builder, text: str) -> None:
    """A symbol in the text beats nothing; nothing at all means the buyer's home currency, at low confidence."""
    if b.inv.currency is not None:
        return
    found = norm.currency(None, text)
    b.inv.currency = found or HOME_CURRENCY
    b.inv.confidence["currency"] = 0.8 if found else 0.5


def _assign_text_field(b: _Builder, name: str, value: str, seen: set[str]) -> None:
    if name in ("total",):  # last total wins: summaries come after line amounts
        b.money(name, value)
    elif name in seen:
        return
    elif name in ("invoice_date", "due_date"):
        b.date(name, value)
    elif name in ("subtotal", "tax", "shipping"):
        b.money(name, value)
    elif name == "invoice_number":
        b.text(name, value.split()[0] if len(value.split()) == 1 else value, norm.invoice_number)
    elif name == "payment_terms":
        b.text(name, value, norm.payment_terms)
    elif name == "currency":
        b.text(name, value, lambda s: norm.currency(s))
    else:
        b.text(name, value)
    seen.add(name)


def _match_item(line: str) -> dict | None:
    if ":" in line and not re.search(r"qty:|unit\s*price:", line, re.I):
        return None
    for pattern in _ITEM_PATTERNS:
        m = pattern.match(line)
        if m:
            return {k: v for k, v in m.groupdict().items() if v is not None}
    return None


PARSERS = {"json": parse_json, "csv": parse_csv, "xml": parse_xml, "text": parse_text, "pdf": parse_text}


def parse(doc: Document) -> Invoice:
    return PARSERS[doc.kind](doc)
