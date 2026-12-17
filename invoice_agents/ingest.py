"""Ingestion: file bytes -> Document -> one or more Invoices.

The file's content decides how it is read, not its extension: a PDF saved as .txt is still a PDF, and a JSON
invoice saved as .txt is still JSON. Text is decoded from UTF-8, UTF-8 with a BOM, or UTF-16, and line endings
are normalized.

Every text layout (key/value lines, dot leaders, pipe or HTML tables, fixed-width columns, CSV, an email body)
is first turned into rows of cells. One interpreter then reads the rows: a row whose cells are column headings
starts a line-item table, a row that starts with a known label sets a field, and prose sentences are matched last.
That keeps each new layout a matter of cell splitting rather than a new parser.
"""

from __future__ import annotations

import csv
import difflib
import email
import email.policy
import hashlib
import html
import io
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import normalize as norm
from .domain import HOME_CURRENCY, Invoice, LineItem, LineKind


class UnreadableDocument(Exception):
    """The file exists but yields no text or structure we can read."""


@dataclass(frozen=True)
class Document:
    path: Path
    kind: str  # json | csv | xml | text | pdf
    sha256: str
    text: str
    data: Any = None


# --- reading bytes --------------------------------------------------------------------------------


def read_document(path: Path) -> Document:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not raw.strip(b" \t\r\n\x00\xef\xbb\xbf\xff\xfe"):
        raise UnreadableDocument("file is empty")
    if b"%PDF-" in raw[:1024]:
        return Document(path, "pdf", digest, _pdf_text(raw))
    text = _decode(raw)
    suffix = path.suffix.lower()
    if suffix == ".eml" or re.match(r"(?:[\w-]+:.*\n)*?(?:MIME-Version|Content-Type):", text, re.I):
        text = _email_body(raw)
    stripped = text.lstrip()
    if stripped[:1] in "{[":
        try:
            return Document(path, "json", digest, text, json.loads(text))
        except json.JSONDecodeError as e:
            if suffix == ".json":
                raise UnreadableDocument(f"invalid JSON: {e}") from e
    if stripped.startswith("<?xml") or re.match(r"<(invoice|Invoice|creditnote|CreditNote)\b", stripped):
        try:
            return Document(path, "xml", digest, text, ET.fromstring(text.encode()))
        except ET.ParseError as e:
            raise UnreadableDocument(f"invalid XML: {e}") from e
    if (outline := _outline(text)) is not None:
        return Document(path, "json", digest, text, outline)
    if suffix == ".csv" or _looks_like_csv(text):
        delimiter = ";" if text.count(";") > text.count(",") else ","
        return Document(path, "csv", digest, text, list(csv.reader(io.StringIO(text), delimiter=delimiter)))
    return Document(path, "text", digest, text)


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif raw.count(b"\x00") > len(raw) // 4 and len(raw) > 8:  # UTF-16 written without a byte-order mark
        text = raw.decode("utf-16-le" if raw[1:2] == b"\x00" else "utf-16-be", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    if "\x00" in text or sum(not (c.isprintable() or c in "\n\r\t\f") for c in text) > len(text) // 10:
        raise UnreadableDocument("binary content in a text file")
    return text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")


_OUTLINE_LINE = re.compile(r"^( *)(- )?([A-Za-z_][\w ]{0,30}?):(?: +(\S.*))?$|^( *)- +(\S.*)$")


def _outline(text: str) -> dict | None:
    """An indented 'key: value' export (YAML-like) as nested dicts and lists, or None when any line is not that shape.
    Values stay strings; the mapping reader parses them like CSV cells."""
    lines = [ln.rstrip() for ln in text.split("\n") if ln.strip() and not ln.lstrip().startswith("#")]
    if (
        len(lines) < 4
        or not all(_OUTLINE_LINE.match(ln) and "  " not in ln.strip() for ln in lines)
        or not any(ln.startswith(" ") for ln in lines)
    ):
        return None

    def indent(i: int) -> int:
        return len(lines[i]) - len(lines[i].lstrip(" "))

    def block(i: int, depth: int) -> tuple[Any, int]:
        if lines[i].lstrip().startswith("- "):
            items: list = []
            while i < len(lines) and indent(i) == depth and lines[i].lstrip().startswith("- "):
                rest = lines[i].lstrip()[2:].lstrip()
                if re.match(r"[A-Za-z_][\w ]*:( |$)", rest):
                    lines[i] = " " * (depth + 2) + rest
                    item, i = block(i, depth + 2)
                else:
                    item, i = rest.strip("'\""), i + 1
                items.append(item)
            return items, i
        mapping: dict = {}
        while i < len(lines) and indent(i) == depth and not lines[i].lstrip().startswith("- "):
            key, _, value = lines[i].strip().partition(":")
            i += 1
            if value.strip():
                mapping[key.strip()] = value.strip().strip("'\"")
            elif i < len(lines) and (indent(i) > depth or (indent(i) == depth and lines[i].lstrip().startswith("- "))):
                mapping[key.strip()], i = block(i, indent(i))
            else:
                mapping[key.strip()] = None
        return mapping, i

    data, end = block(0, indent(0))
    return data if end == len(lines) and isinstance(data, dict) else None


def _looks_like_csv(text: str) -> bool:
    lines = [ln for ln in text.splitlines() if ln.strip()][:12]
    if len(lines) < 3:
        return False
    for sep in (",", ";"):
        counts = [ln.count(sep) for ln in lines]
        if (
            min(counts) >= 1
            and sum(c == counts[-1] for c in counts) >= len(lines) - 2
            and not any("  " in ln for ln in lines)
        ):
            return True
    return False


def _email_body(raw: bytes) -> str:
    """The text of an email: its plain-text part (or HTML part made plain), with the From and Subject headers kept
    on top so the vendor and invoice number they carry can still be read."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    part = msg.get_body(preferencelist=("plain", "html"))
    body = part.get_content() if part is not None else ""
    if part is not None and part.get_content_type() == "text/html":
        body = _html_to_text(body)
    headers = [f"{h}: {msg[h]}" for h in ("From", "Subject", "Date") if msg[h]]
    return "\n".join(headers) + "\n\n" + body.replace("\r\n", "\n")


def _pdf_text(raw: bytes) -> str:
    import pypdf  # chosen by experiments/pdf_libs.py

    try:
        reader = pypdf.PdfReader(io.BytesIO(raw))
        if reader.is_encrypted and not reader.decrypt(""):
            raise UnreadableDocument("PDF is password-protected")
        text = "\f".join(page.extract_text() or "" for page in reader.pages)
    except UnreadableDocument:
        raise
    except Exception as e:  # pypdf raises many types for corrupt files
        if "decrypt" in str(e).lower() or "password" in str(e).lower():
            raise UnreadableDocument("PDF is password-protected") from e
        raise UnreadableDocument(f"PDF could not be parsed: {e}") from e
    if not text.replace("\f", "").strip():
        raise UnreadableDocument("PDF has no text layer (a scanned image; there is no OCR offline)")
    return text


def _html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", s)
    s = re.sub(r"(?i)</tr\s*>|<br\s*/?>|</p\s*>|</h\d\s*>|</div\s*>|</li\s*>|</title\s*>|</table\s*>", "\n", s)
    s = re.sub(r"(?i)<t[dh]\b[^>]*>", "\t", s)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s)


# --- building an Invoice --------------------------------------------------------------------------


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


# --- structured formats -------------------------------------------------------------------------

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
    "payment_terms": ["payment_terms", "terms"],
    "notes": ["notes", "note", "memo", "remarks", "comments", "message"],
    "document_type": ["document_type", "doc_type", "type", "kind"],
    "amount_in_words": ["amount_in_words", "total_in_words", "in_words", "amount_words"],
    "payee": [
        "payable_to",
        "pay_to",
        "remit_to",
        "remit_payment_to",
        "beneficiary",
        "make_checks_payable_to",
        "remittance_name",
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
    ],
    "quantity": ["quantity", "qty", "units", "count"],
    "unit_price": ["unit_price", "price", "rate", "unit_cost", "price_each"],
    "amount": ["amount", "line_total", "total", "extended", "ext", "net", "line_amount", "net_amount"],
    "note": ["note", "notes", "comment"],
    "discount": ["discount", "discount_amount", "disc", "discount_percent", "discount_pct"],
    "tax": ["tax", "line_tax", "tax_amount", "vat"],
}


def _canon(key: str) -> str:
    key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key).strip())  # camelCase -> camel_case
    return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")


def _pick(d: dict, names: list[str], scalar: bool = False) -> Any:
    lowered = {_canon(k): v for k, v in d.items()}
    for n in names:
        if n in lowered and lowered[n] not in (None, "") and not (scalar and isinstance(lowered[n], (dict, list))):
            return lowered[n]
    return None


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


# --- text: rows of cells ------------------------------------------------------------------------

_LABELS = {
    "invoice_number": [
        "invoice number",
        "invoice no",
        "invoice num",
        "inv no",
        "inv",
        "invoice",
        "inv #",
        "invoice #",
        "invoice id",
        "reference",
        "ref",
        "ref no",
        "bill no",
        "bill number",
        "document no",
        "document number",
        "doc no",
        "rechnungsnummer",
        "invoice ref",
    ],
    "vendor_name": [
        "vendor",
        "vndr",
        "supplier",
        "from",
        "bill from",
        "seller",
        "vendor name",
        "sold by",
        "issued by",
        "lieferant",
        "supplier name",
    ],
    "invoice_date": [
        "date",
        "dt",
        "invoice date",
        "issue date",
        "inv date",
        "date issued",
        "issued",
        "issued on",
        "rechnungsdatum",
        "billing date",
        "invoice dt",
        "date of issue",
    ],
    "due_date": [
        "due date",
        "due dt",
        "due",
        "payment due",
        "due by",
        "pay by",
        "due on",
        "payment due date",
        "fälligkeitsdatum",
        "faelligkeitsdatum",
        "fällig",
        "faellig",
    ],
    "payment_terms": [
        "payment terms",
        "pymnt terms",
        "terms",
        "pmt terms",
        "pay terms",
        "zahlungsbedingungen",
        "terms of payment",
    ],
    "total": [
        "total",
        "total amount",
        "amt",
        "amount",
        "grand total",
        "amount due",
        "total due",
        "balance due",
        "invoice total",
        "balance",
        "total payable",
        "amount payable",
        "gesamt",
        "gesamtbetrag",
        "please pay",
        "total amount due",
        "net payable",
        "endbetrag",
    ],
    "subtotal": [
        "subtotal",
        "sub total",
        "sub-total",
        "net",
        "net amount",
        "net total",
        "merchandise total",
        "merchandise",
        "goods total",
        "zwischensumme",
        "total before tax",
        "items total",
        "nettobetrag",
        "netto",
    ],
    "tax": ["tax", "sales tax", "vat", "gst", "hst", "mwst", "ust", "tax amount", "total tax"],
    "shipping": [
        "shipping",
        "freight",
        "delivery",
        "s&h",
        "shipping & handling",
        "shipping and handling",
        "handling",
        "handling fee",
        "postage",
        "fuel surcharge",
        "surcharge",
        "service fee",
        "fee",
        "fees",
        "versand",
        "carriage",
    ],
    "discount": [
        "discount",
        "volume discount",
        "trade discount",
        "less discount",
        "rabatt",
        "early payment discount",
        "promotional discount",
    ],
    "currency": ["currency", "währung", "waehrung", "ccy", "currency code"],
    "notes": ["notes", "note", "memo", "remarks", "comments", "message", "hinweis", "special instructions"],
    "amount_in_words": ["amount in words", "in words", "total in words", "the sum of", "say", "amount words"],
    "payee": [
        "payable to",
        "make checks payable to",
        "make cheques payable to",
        "pay to",
        "remit payment to",
        "remit to",
        "beneficiary",
        "account name",
        "pay to the order of",
        "payee",
        "remittance to",
    ],
    "document_type": ["document type", "document", "doc type"],
    "line_tax": ["tax on line", "line tax", "tax on this line", "item tax", "tax for line"],
    "ignore": [
        "bill to",
        "ship to",
        "sold to",
        "customer",
        "address",
        "attn",
        "attention",
        "phone",
        "email",
        "tel",
        "po",
        "po number",
        "purchase order",
        "page",
        "to",
        "cc",
        "account",
        "iban",
        "swift",
        "bic",
        "routing",
        "bank",
        "tax id",
        "ein",
        "vat id",
    ],
}
_LABEL_INDEX = {label: name for name, labels in _LABELS.items() for label in labels}
_COLUMNS = {
    "description": [
        "item",
        "items",
        "description",
        "desc",
        "product",
        "part",
        "part #",
        "part no",
        "sku",
        "artikel",
        "product code",
        "item code",
        "code",
        "item description",
        "article",
        "service",
        "details",
        "bezeichnung",
    ],
    "quantity": ["qty", "quantity", "units", "menge", "count", "qty ordered", "anzahl"],
    "unit_price": [
        "unit price",
        "price",
        "rate",
        "unit cost",
        "einzelpreis",
        "unit",
        "each",
        "price each",
        "cost",
        "unit price usd",
    ],
    "amount": [
        "amount",
        "total",
        "line total",
        "ext",
        "extended",
        "betrag",
        "net",
        "line amount",
        "ext price",
        "extended price",
        "gesamtpreis",
    ],
    "tax": ["tax", "vat", "line tax", "tax amount", "mwst"],
    "discount": ["discount", "disc", "disc %", "discount %", "rabatt"],
    "field:invoice_number": ["invoice number", "invoice #", "invoice no", "inv no", "inv #"],
    "field:vendor_name": ["vendor", "supplier", "seller"],
    "field:invoice_date": ["date", "invoice date", "issue date"],
    "field:due_date": ["due date", "due"],
    "field:currency": ["currency"],
    "field:payment_terms": ["terms", "payment terms"],
}
_COLUMN_INDEX = {label: role for role, labels in _COLUMNS.items() for label in labels}
_SUMMARY = {
    "line_tax",
    "total",
    "subtotal",
    "tax",
    "shipping",
    "discount",
    "amount_in_words",
    "currency",
    "payee",
    "notes",
    "payment_terms",
}
_TITLE_NUMBER = re.compile(
    r"^(?:tax\s+)?invoice\s*(?:#|no\.?|number)?\s*:?\s*([A-Za-z]{0,5}[-#]?\d[\w-]*)$", re.I
)  # "TAX INVOICE 2026-46465"
_LETTERHEAD = re.compile(
    r"(?!(?:tax\s+)?invoice\b|credit\b|bill\b|statement\b)[A-Za-z][\w&.,' -]{2,60}", re.I
)  # a name, no digits or colon
_EMAIL_HEADER = re.compile(r"^(From|To|Cc|Subject|Date|Sent|Reply-To)\s*:\s*(.*)$", re.I)
_SIGN_OFF = re.compile(
    r"^(?:thanks|thank you|many thanks|regards|best regards|kind regards|warm regards|sincerely|best|cheers|yours "
    r"truly)\b[\w ,!.]*$",
    re.I,
)
_ROLE_WORDS = re.compile(
    r"\b(?:billing|accounts receivable|accounts payable|a/r|ar team|invoicing|finance|team|department|dept)\b", re.I
)
_DATE_TEXT = (
    r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}|[A-Z][a-z]{2,8}\.? \d{1,2}(?:st|nd|rd|th)?,? \d{4}"
    r"|\d{1,2} [A-Z][a-z]{2,8}\.?,? \d{4})"
)


def _label_key(label: str) -> str:
    key = re.sub(r"\(.*?\)", "", label.lower()).replace("**", "")
    key = re.sub(r"[^a-zäöüß#&%/ ]", " ", key)
    return re.sub(r"\s+", " ", key).strip(" /")


def _label_name(label: str) -> str | None:
    key = _label_key(label)
    if not key or len(key) > 40:
        return None
    if key in _LABEL_INDEX:
        return _LABEL_INDEX[key]
    if re.match(r"(?:sales |state |local )?(?:tax|vat|gst|hst|mwst)\b", key):
        return "tax"
    if re.search(r"\bdiscount\b|\brabatt\b", key):
        return "discount"
    if re.search(r"\b(?:shipping|freight|handling|delivery|surcharge|fee)\b", key):
        return "shipping"
    if re.search(r"\b(?:payable to|remit)\b", key):
        return "payee"
    if re.search(r"\b(?:total|balance|amount) (?:due|payable)\b|^grand total|^total\b", key):
        return "total"
    close = difflib.get_close_matches(key, _LABEL_INDEX, n=1, cutoff=0.85)
    return _LABEL_INDEX[close[0]] if close else None


def _column_role(cell: str) -> str | None:
    key = _label_key(cell).replace("%", "").strip()
    return _COLUMN_INDEX.get(key) or _COLUMN_INDEX.get(key.rstrip("s"))


def _split_line(line: str) -> list[str]:
    s = re.sub(r"(\S)\s+:(\s|$)", r"\1:\2", line.replace("**", "").replace("__", "").rstrip())  # "DUE    : Jul 1"
    if re.fullmatch(r"\s*[|+]?[\s\-=_:|+*]{3,}[|+]?\s*", s):
        return []  # a rule line or a table separator
    if s.strip().startswith("|") or s.count("|") >= 2:
        cells = [c.strip() for c in s.strip().strip("|").split("|")]
    elif "\t" in s:
        cells = [c.strip() for c in s.split("\t")]
    else:
        s = re.sub(r"\s*\.{3,}\s*", "  ", s)  # dot leaders separate a label from its value
        cells = [c.strip() for c in re.split(r"\s{2,}", s.strip())]
    out: list[str] = []
    for cell in cells:  # 'Invoice Date: 2026-03-04' inside one cell is a label and a value
        m = re.match(r"^([A-Za-zÄÖÜäöüß][\w .#&/'-]{0,40}?)\s*(\([^)]*\))?\s*:\s+(\S.*)$", cell)
        if m and not re.match(r"^\d", m.group(1)):
            out += [f"{m.group(1)}{' ' + m.group(2) if m.group(2) else ''}:", m.group(3)]
        else:
            out.append(cell)
    return out


@dataclass
class _Reader:
    b: _Builder
    seen: set[str] = field(default_factory=set)
    table: list[str | None] | None = None
    header_spans: list[tuple[int, int]] | None = None  # where each heading sits on a fixed-width header line
    pending_fields: list[str | None] | None = None
    candidates: dict[str, str] = field(
        default_factory=dict
    )  # vendor and invoice-number fallbacks from email headers and sign-offs

    def row(self, cells: list[str], line: str) -> None:
        for k, cell in enumerate(
            cells
        ):  # a document title that carries the number is a fallback, not a field of its own
            if m := _TITLE_NUMBER.match(cell):
                self.candidates.setdefault("invoice_number", m.group(1))
                cells[k] = ""
        nonempty = [c for c in cells if c]
        if not nonempty:
            return
        roles = [_column_role(c) for c in cells]
        known = [r for r in roles if r]
        if (
            "description" in known
            and ({"quantity", "amount", "unit_price"} & set(known))
            and len(known) >= len(nonempty) - 1
        ):
            self.table, self.pending_fields = roles, None
            self.header_spans = _spans(line, cells)
            return
        if (
            len(nonempty) >= 2
            and all(_label_name(c) in _LABELS and not c.endswith(":") for c in nonempty)
            and not any(re.search(r"\d", c) for c in nonempty)
            and any(_label_name(c) not in ("ignore", None) for c in nonempty)
        ):
            self.pending_fields = [_label_name(c) for c in cells]
            return
        if self.pending_fields and len(cells) == len(self.pending_fields):
            for name, value in zip(self.pending_fields, cells, strict=False):
                if name and name != "ignore" and value:
                    self.assign(name, value, "")
            self.pending_fields = None
            return
        self.pending_fields = None
        if self._inline_item(cells):
            return
        if (self.table is None or len(nonempty) <= 2) and self._label_value(cells, boxed="|" in line):
            return
        if self.table is not None and self._table_item(cells, line):
            return
        if self._prose_item(line):
            return
        self._prose_fields(line)

    def _label_value(self, cells: list[str], boxed: bool = False) -> bool:
        """'Label: value' pairs, several to a row when the layout puts them side by side. In a boxed layout a column
        may hold an address beside another column's label, so unlabelled cells are passed over there."""
        handled, i = False, 0
        while i < len(cells):
            if not cells[i] or (boxed and not cells[i].endswith(":") and _label_name(cells[i]) is None):
                i += 1
                continue
            label = cells[i]
            name = _label_name(label.rstrip(":"))
            j, values = i + 1, []
            while j < len(cells) and not (cells[j].endswith(":") and _label_name(cells[j].rstrip(":"))):
                if cells[j]:
                    values.append(cells[j])
                j += 1
            if name is None or not values or (self.table is not None and name not in _SUMMARY | {"ignore"}):
                return handled
            if name in ("total", "subtotal", "tax"):
                self.table = None
            if name != "ignore":
                self.assign(
                    name,
                    values[-1]
                    if name in ("total", "subtotal", "tax", "shipping", "discount", "line_tax")
                    else " ".join(values),
                    label,
                )
            handled, i = True, j
        return handled

    def assign(self, name: str, value: str, label: str) -> None:
        b, value = self.b, value.strip()
        if name == "vendor_name" and ("@" in value or not re.search(r"[^\W\d_]", value)):
            return  # an email header "From:" is not the vendor
        if name == "invoice_number" and not re.search(r"\d", value):
            return
        if name == "tax":
            pct = re.search(r"([\d.,]+)\s*%", label)
            if pct and b.inv.tax_rate is None:
                b.inv.tax_rate = norm.rate(pct.group(1).replace(",", ".") + "%")
        if name == "total":  # the last total wins: summaries come after line amounts
            b.money(name, value)
            m = re.search(r"\b(USD|EUR|GBP|CAD|AUD|CHF|JPY|MXN)\b|(US\$|C\$|CA\$)", label + " " + value)
            if m and b.inv.currency is None:
                b.inv.currency = norm.currency(m.group(0))
        elif name == "shipping":
            b.add_charge(value)
        elif name == "line_tax":
            if b.inv.line_items:
                b.inv.line_items[-1].tax = b.amount(value)
        elif name == "discount":
            b.add_discount(value)
        elif name in self.seen:
            return
        elif name in ("invoice_date", "due_date"):
            b.date(name, value)
        elif name in ("subtotal", "tax"):
            b.money(name, value)
        elif name == "invoice_number":
            whole = re.fullmatch(r"[A-Za-z]{1,5}[\s#-]*\d[\w-]*", value)
            b.text(
                name,
                value if whole else next((t for t in value.split() if re.search(r"\d", t)), value),
                norm.invoice_number,
            )
        elif name == "payment_terms":
            b.text(name, value, norm.payment_terms)
        elif name == "currency":
            b.text(name, value, lambda s: norm.currency(s))
        elif name == "document_type":
            if re.search(r"credit", value, re.I):
                b.inv.document_type = "credit_memo"
        elif name == "payee":
            if re.match(r"^\d", value):
                return  # a street address, not a name
            b.text(name, re.split(r",\s*\d|\s{2,}", value)[0])
        elif name == "vendor_name":
            b.text(name, _ROLE_WORDS.sub("", re.sub(r"<[^>]*>", "", value)).strip(" ,-"))
        else:
            b.text(name, value)
        self.seen.add(name)

    def _inline_item(self, cells: list[str]) -> bool:
        """A line item whose cells carry their own labels.

        For example 'WB-200    qty: 3    unit price: $500.00    amount: $1,500.00'."""
        labelled: dict[str, str] = {}
        bare: list[str] = []
        i = 0
        while i < len(cells):
            role = _column_role(cells[i].rstrip(":")) if cells[i].endswith(":") else None
            if role and i + 1 < len(cells):
                labelled[role] = cells[i + 1]
                i += 2
                continue
            bare.append(cells[i])
            i += 1
        if "quantity" not in labelled or not ({"unit_price", "amount"} & labelled.keys()) or len(bare) != 1:
            return False
        self.b.line(
            bare[0],
            labelled["quantity"],
            labelled.get("unit_price"),
            labelled.get("amount"),
            None,
            labelled.get("discount"),
            labelled.get("tax"),
        )
        return True

    def _table_item(self, cells: list[str], line: str) -> bool:
        roles = self.table
        assert roles is not None, "table rows are read only after a header sets the roles"
        header_spans = self.header_spans
        values: dict[str, str]
        if len(cells) == len(roles):
            values = {r: c for r, c in zip(roles, cells, strict=False) if r and c}
        elif header_spans and (
            spans := _spans(line, cells)
        ):  # fixed width: each cell goes under the heading it overlaps
            values = {}
            for cell, span in zip(cells, spans, strict=False):
                col = max(
                    range(len(roles)),
                    key=lambda k: (_overlap(span, header_spans[k]), -abs(sum(span) - sum(header_spans[k]))),
                )
                role = roles[col]
                if role and cell:
                    values.setdefault(role, cell)
        else:  # fixed-width columns with an empty cell: description first, then the numbers in column order
            words = [c for c in cells if c and not re.fullmatch(r"[-$€£(]?[\d.,%)]+\s*[A-Z]{0,3}", c)]
            numbers = [c for c in cells if c and c not in words]
            if not words:
                return False
            values = {
                "description": words[0],
                **dict(
                    zip(
                        [r for r in roles if r not in ("description", None) and not r.startswith("field:")],
                        numbers,
                        strict=False,
                    )
                ),
            }
        desc = values.get("description")
        if (
            not desc
            or not re.search(r"[^\W\d_]", desc)
            or _label_name(desc.rstrip(":")) in ("total", "subtotal", "tax")
        ):
            return False
        for role, value in values.items():
            if role.startswith("field:") and role[6:] not in self.seen:
                self.assign(role[6:], value, "")
        before = len(self.b.inv.line_items) + len(self.b.inv.unparsed)
        self.b.line(
            desc,
            values.get("quantity"),
            values.get("unit_price"),
            values.get("amount"),
            None,
            values.get("discount"),
            values.get("tax"),
        )
        return len(self.b.inv.line_items) + len(self.b.inv.unparsed) > before

    def _prose_item(self, line: str) -> bool:
        text = re.sub(r"\s*\.{3,}\s*", " = ", line)
        if ":" in text and not re.search(r"qty:|unit\s*price:", text, re.I):
            return False
        for pattern in _ITEM_PATTERNS:
            m = pattern.match(text)
            if m:
                g = {k: v for k, v in m.groupdict().items() if v is not None}
                self.b.line(g["desc"], g["qty"], g.get("price"), g.get("amount"), g.get("note"), g.get("discount"))
                return True
        return False

    def _prose_fields(self, line: str) -> None:
        if "invoice_number" not in self.seen and (
            m := re.search(
                r"\b(?:invoice|inv)\.?\s+(?:number\s+|no\.?\s*|#\s*)?(?=[A-Z0-9/-]*\d)([A-Z0-9][A-Z0-9/\-]{2,})\b",
                line,
                re.I,
            )
        ):
            self.candidates.setdefault("invoice_number", m.group(1))
        if "invoice_date" not in self.seen and (m := re.search(rf"\bdated\s+(?:on\s+)?({_DATE_TEXT})", line)):
            self.assign("invoice_date", m.group(1), "")
        if "due_date" not in self.seen and (
            m := re.search(rf"\bdue\s+(?:by|on|date is|no later than)?\s*({_DATE_TEXT})", line, re.I)
        ):
            self.assign("due_date", m.group(1), "")
        if (
            "payee" not in self.seen
            and (
                m := re.search(
                    r"\b(?:payable to|remit (?:payment )?to|pay to the order of)\s+([A-Z][\w&.,' "
                    r"-]{2,60}?)(?:[.;]|\s+at\b|\s+using\b|$)",
                    line,
                    re.I,
                )
            )
            and not re.match(r"\d", m.group(1))
        ):
            self.assign("payee", m.group(1), "")
        if "amount_in_words" not in self.seen and (
            m := re.search(
                r"\b(?:the sum of|amount in words)\s*:?\s*([a-z][a-z -]+(?:dollars?)?(?: and [\w/ -]+)?)", line, re.I
            )
        ):
            self.assign("amount_in_words", m.group(1), "")


_NUM = r"-?(?:[A-Z]{3}\s?|US\$\s?|C\$\s?)?[$€£]?\s?\(?-?[\d,.]*[\dOolI][\d,.OolI]*\)?"
_DESC = r"[A-Za-z][\w ()\-–./&#]*?"
_ITEM_PATTERNS = [
    re.compile(
        rf"^\s*(?:[-•*]\s+)?(?P<desc>{_DESC})\s+qty:?\s*(?P<qty>-?[\d,]+)\s+(?:unit\s*price:?\s*|@\s*)(?P<price>{_NUM})"
        rf"(?:\s*(?:ea|each))?(?:\s*=\s*(?P<amount>{_NUM}))?\s*$",
        re.I,
    ),
    re.compile(
        rf"^\s*(?:[-•*]\s+)?(?P<desc>{_DESC})\s+[x×](?P<qty>\d+)\s+(?P<price>{_NUM})"
        rf"(?:\s*(?:ea|each))?(?:\s*=\s*(?P<amount>{_NUM}))?\s*$",
        re.I,
    ),
    re.compile(
        rf"^\s*(?:[-•*]\s+)?(?P<qty>-?\d+)\s*[x×]\s*(?P<desc>{_DESC})\s*(?:@|at)\s*(?P<price>{_NUM})"
        rf"(?:\s*(?:ea|each|/ea|per unit))?"
        rf"(?:\s*,?\s*(?:less|minus|disc(?:ount)?\.?:?)\s+(?P<discount>\d+(?:\.\d+)?\s*%|{_NUM})"
        r"(?:\s+(?:off|discount))?)?"
        rf"(?:\s*=\s*(?P<amount>{_NUM}))?(?:\s*\((?P<note>[^)]*)\))?\s*$",
        re.I,
    ),
    re.compile(
        rf"^\s*(?:[-•*]\s+)?(?P<desc>{_DESC})\s+(?P<qty>-?\d+)\s+(?P<price>{_NUM})(?:\s+(?P<amount>{_NUM}))?"
        r"(?:\s+(?P<note>[A-Za-z][\w .\-]*))?\s*$"
    ),
    re.compile(rf"^\s*(?:[-•*]\s+)?(?P<qty>-?\d+)\s+(?P<desc>{_DESC})\s+(?P<price>{_NUM})\s+(?P<amount>{_NUM})\s*$"),
]


def _spans(line: str, cells: list[str]) -> list[tuple[int, int]] | None:
    """Start and end column of each cell on the printed line, or None when the cells cannot be found in order."""
    out, pos = [], 0
    for cell in cells:
        at = line.find(cell, pos) if cell else pos
        if at < 0:
            return None
        out.append((at, at + len(cell)))
        pos = at + len(cell)
    return out


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> int:
    return max(0, min(a[1], b[1]) - max(a[0], b[0]))


def _split_invoices(text: str) -> list[str]:
    """Several invoices in one text: a new one starts where a second invoice number appears after a total.
    Each part must carry its own number and total, or the text is kept whole."""
    lines = text.split("\n")
    parts, start, has_total, has_number = [], 0, False, False
    for i, line in enumerate(lines):
        if "\f" in line and has_total:
            parts.append("\n".join(lines[start:i] + [line.split("\f")[0]]))
            lines[i] = line.split("\f")[-1]
            start, has_total, has_number = i, False, False
        names = {_label_name(c.rstrip(":")) for c in _split_line(line.replace("\f", "")) if c}
        if "invoice_number" in names or re.match(r"^\s*invoice\s*#\s*\S+\s*$", line, re.I):
            if has_total and has_number:
                cut = max((j for j in range(start, i) if not lines[j].strip()), default=i)
                cut = cut if cut > start else i
                parts.append("\n".join(lines[start:cut]))
                start, has_total = cut, False
            has_number = True
        if "total" in names:
            has_total = True
    parts.append("\n".join(lines[start:]))
    return parts if len(parts) > 1 else [text]


def _read_rows(rows: list[list[str]], text: str, confidence: float) -> Invoice:
    reader = _Reader(_Builder(confidence, norm.uses_decimal_comma(text)))
    for cells in rows:
        reader.row(cells, " ".join(c for c in cells if c))
    return _finish_text(reader, text)


def parse_text(text: str) -> Invoice:
    text = text.replace("\f", "\n")
    if re.search(r"<t[dh]\b|<tr\b", text, re.I):
        text = _html_to_text(text)
    reader = _Reader(_Builder(0.9, norm.uses_decimal_comma(text)))
    lines = text.split("\n")
    i, signing_off, previous = 0, False, ""
    for raw_line in lines:
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if re.match(r"^\s*\d+\s+[A-Za-z]", line) and _LETTERHEAD.fullmatch(previous):
            reader.candidates.setdefault("vendor_letterhead", previous)
        previous = line.strip()
        if (m := _EMAIL_HEADER.match(line)) and i < 8:
            header, value = m.group(1).lower(), m.group(2).strip()
            if header == "from" and value:
                reader.candidates.setdefault(
                    "vendor_name", _ROLE_WORDS.sub("", re.sub(r"<[^>]*>|\S+@\S+", "", value)).strip(" ,\"'-")
                )
            elif header == "subject":
                reader._prose_fields(value)
            elif header in ("date", "sent"):
                reader.candidates.setdefault("invoice_date", value)
            i += 1
            continue
        i += 1
        if _SIGN_OFF.match(line.strip()):
            signing_off = True
            continue
        if signing_off:
            if (
                not _ROLE_WORDS.fullmatch(line.strip())
                and re.search(r"[^\W\d_]{2}", line)
                and not re.match(r"^\s*\d", line)
            ):
                reader.candidates.setdefault("vendor_signature", line.strip())
            continue
        m = re.match(r"^\s*invoice\s*#\s*(\S+)\s*$", line, re.I)
        if m and "invoice_number" not in reader.seen:
            reader.assign("invoice_number", m.group(1), "")
            continue
        if re.match(r"^\s*(?:credit\s+(?:memo|note)|gutschrift)\b", line, re.I):
            reader.b.inv.document_type = "credit_memo"
        reader.row(_split_line(line), line)
    return _finish_text(reader, text)


def _finish_text(reader: _Reader, text: str) -> Invoice:
    b, c = reader.b, reader.candidates
    if b.inv.vendor_name is None:
        vendor = c.get("vendor_signature") or c.get("vendor_name") or c.get("vendor_letterhead")
        if vendor:
            b.text("vendor_name", vendor)
            b.inv.confidence["vendor_name"] = 0.8
    if b.inv.invoice_number is None and c.get("invoice_number"):
        b.text("invoice_number", c["invoice_number"], norm.invoice_number)
    if "invoice_date" not in b.raw_dates and c.get("invoice_date"):
        b.date("invoice_date", re.sub(r"^\w{3},\s*|\s+\d{1,2}:\d{2}.*$", "", c["invoice_date"]))
    if b.inv.payment_terms is None and (
        m := re.search(r"\bnet\s?(\d{1,3})(\s+(?:eom|end of (?:the )?month))?\b", text, re.I)
    ):
        b.text("payment_terms", m.group(0), norm.payment_terms)
    if re.search(
        r"^\s*(?:\W*\s*)?(?:subject:.*)?credit\s+(?:memo|note)\b|\b(?:our|this|the following|attached) credit "
        r"(?:memo|note)\b",
        text[:600],
        re.I | re.M,
    ):
        b.inv.document_type = "credit_memo"
    return b.finish(text)


def parse(doc: Document) -> list[Invoice]:
    """Every invoice in the document, in order. Most documents hold one."""
    if doc.kind == "json":
        invoices = parse_json(doc)
    elif doc.kind == "csv":
        invoices = [parse_csv(doc)]
    elif doc.kind == "xml":
        invoices = [parse_xml(doc)]
    else:
        parts = _split_invoices(doc.text)
        invoices = [parse_text(p) for p in parts]
        if len(invoices) > 1 and not all(inv.invoice_number and inv.total is not None for inv in invoices):
            whole = parse_text(doc.text)
            whole.unparsed["document"] = f"{len(parts)} invoice numbers, but not every one has its own total"
            invoices = [whole]
    if len(invoices) > 1:
        for i, inv in enumerate(invoices, 1):
            inv.part = i
    return invoices
