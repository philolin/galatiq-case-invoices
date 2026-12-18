"""Shared label tables and helpers: which words name which field or column, and how a line splits into cells."""

from __future__ import annotations

import difflib
import re
from typing import Any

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
        "account holder",
        "beneficiary name",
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
        "item #",
        "item no",
        "item number",
        "product name",
        "part number",
    ],
    "quantity": ["qty", "quantity", "units", "menge", "count", "qty ordered", "anzahl", "qty shipped", "qty billed"],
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
        "sales price",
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
        "extension",
        "total price",
        "ext amount",
    ],
    "tax": ["tax", "vat", "line tax", "tax amount", "mwst"],
    "discount": ["discount", "disc", "disc %", "discount %", "rabatt"],
    "field:invoice_number": [
        "invoice number",
        "invoice #",
        "invoice no",
        "inv no",
        "inv #",
        "num",
        "doc no",
        "invoice",
    ],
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


_ORG_SUFFIX = (
    r"(?:inc|llc|ltd|co|corp|corporation|company|limited|gmbh|plc|ag|sa|bv|pty|group|partners|industries|supply"
    r"|supplies|distributors|distribution|manufacturing|enterprises|international|intl|holdings|trading|systems"
    r"|solutions|services|works|technologies|logistics|materials|components|parts|products|wholesale|associates)"
)


def _organization(line: str) -> str | None:
    """The company in a signature or contact line: 'Gadgets Co. | Accounts Receivable' -> 'Gadgets Co.'. Only a
    part that ends in a company word counts, so a person's name never does."""
    parts = re.split(rf"\s*\|\s*|\s+[-–—·•]+\s+|,\s+(?!{_ORG_SUFFIX}\b)", line.strip(), flags=re.I)
    return next((p.strip() for p in parts if re.search(rf"[^\W\d_]{{2}}.*\b{_ORG_SUFFIX}\.?$", p.strip(), re.I)), None)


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
    if (bare := key.removeprefix("please ")) in _LABEL_INDEX:  # 'Please pay by' is 'pay by', not 'please pay'
        return _LABEL_INDEX[bare]
    if re.match(r"(?:sales |state |local )?(?:tax|vat|gst|hst|mwst)\b", key):
        return "tax"
    if re.search(r"\bdiscount\b|\brabatt\b", key):
        return "discount"
    if re.search(r"\b(?:shipping|freight|handling|delivery|surcharge|fee)\b", key):
        return "shipping"
    if re.search(r"\b(?:payable to|remit)\b", key):
        return "payee"
    if re.search(
        r"\b(?:total|balance|amount) (?:due|payable)\b|^grand total|^total\b|^invoice (?:amount|total)\b", key
    ):
        return "total"
    if re.search(r"\bdue\b.*\bdate\b|\bdate due\b", key):  # 'Invoice Due Date' is not the invoice date
        return "due_date"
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
    elif s.count(" / ") >= 2:  # 'Invoice CMG-5 / Date 2026-10-02 / Terms Net 30'
        cells = [c.strip() for c in s.split(" / ")]
    elif "\t" in s:
        cells = [c.strip() for c in s.split("\t")]
    else:
        s = re.sub(r"\s*\.{3,}\s*", "  ", s)  # dot leaders separate a label from its value
        cells = [c.strip() for c in re.split(r"\s{2,}", s.strip())]
    out: list[str] = []
    for cell in cells:  # 'Invoice Date: 2026-03-04' inside one cell is a label and a value
        m = re.match(r"^([A-Za-zÄÖÜäöüß][\w .#&/'-]{0,40}?)\s*(\([^)]*\))?\s*:\s+(\S.*)$", cell)
        if m and not re.match(r"^\d", m.group(1)):
            out += [f"{m.group(1)}{' ' + m.group(2) if m.group(2) else ''}:", *_more_labels(m.group(3))]
        elif m := _bare_label(cell):
            out += [f"{m.group(1)}:", m.group(2)]
        else:
            out.append(cell)
    return out


def _more_labels(value: str) -> list[str]:
    """'March 3, 2026 Terms: Net 30 Due: April 2, 2026' -> the date, then each further label and its value. Only a
    known label splits the value, so a colon inside an ordinary value stays put."""
    for colon in re.finditer(r":\s+(?=\S)", value):
        words = value[: colon.start()].split(" ")
        for n in range(min(4, len(words) - 1), 0, -1):
            label = " ".join(words[-n:])
            if re.fullmatch(r"[A-Za-z][A-Za-z .#&/'-]*", label) and (_label_name(label) or _column_role(label)):
                head = " ".join(words[:-n]).strip()
                return [head, f"{label}:", *_more_labels(value[colon.end() :])]
    return [value]


_MONEY_LABELS = ("total", "subtotal", "tax", "shipping", "discount")


def _bare_label(cell: str) -> re.Match | None:
    """'issued 2026-06-01' or 'ref GSCP-77' in a cell of its own: a header label printed without its colon."""
    money = re.fullmatch(
        r"([A-Za-z][A-Za-z .#]{0,30}?(?:\s*\([^)]*\))?)\s+((?:[A-Z]{3}\s?)?[$€£]?\s?-?\d[\d,]*\.\d{2}(?:\s?[A-Z]{3})?)",
        cell.strip(),
    )
    if money and _label_name(re.sub(r"\s*\([^)]*\)$", "", money.group(1))) in _MONEY_LABELS:
        return money  # 'Total Due $3,250.00': a summary amount printed without its colon
    m = re.fullmatch(rf"([A-Za-z][A-Za-z .#]{{0,20}}?)\s+({_DATE_TEXT}|[\w/-]*\d[\w/-]*)", cell.strip())
    if not m:
        return None
    name = _label_name(m.group(1))
    is_date = bool(re.fullmatch(_DATE_TEXT, m.group(2)))
    return (
        m if (name in ("invoice_date", "due_date") and is_date) or (name == "invoice_number" and not is_date) else None
    )


def _canon(key: str) -> str:
    key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key).strip())  # camelCase -> camel_case
    return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")


def _pick(d: dict, names: list[str], scalar: bool = False) -> Any:
    lowered = {_canon(k): v for k, v in d.items()}
    for n in names:
        if n in lowered and lowered[n] not in (None, "") and not (scalar and isinstance(lowered[n], (dict, list))):
            return lowered[n]
    return None
