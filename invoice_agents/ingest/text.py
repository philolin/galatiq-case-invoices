"""Text and PDF invoices: split a document into invoices and read each one from its rows of cells."""

from __future__ import annotations

import re

from .. import normalize as norm
from ..domain import Invoice
from .builder import _Builder
from .document import _html_to_text
from .labels import (
    _EMAIL_HEADER,
    _LETTERHEAD,
    _ROLE_WORDS,
    _SIGN_OFF,
    _column_role,
    _label_name,
    _organization,
    _split_line,
)
from .reader import _Reader

_FORWARDED = re.compile(
    r"^\s*(?:-{2,}\s*(?:original message|forwarded message)\s*-{2,}|begin forwarded message:?)\s*$", re.I
)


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
    i, signing_off, previous, in_email = 0, False, "", False
    for raw_line in lines:
        line = raw_line.rstrip()
        if not line.strip():
            continue
        if re.match(r"^\s*\d+\s+[A-Za-z]", line) and _is_letterhead(previous):
            reader.candidates.setdefault("vendor_letterhead", previous)
        previous = line.strip()
        if _FORWARDED.match(line):  # the forwarded message's own headers name the sender, not the person forwarding
            i = 0
            for name in ("vendor_name", "invoice_date"):
                reader.candidates.pop(name, None)
            continue
        if (m := _EMAIL_HEADER.match(line)) and i < 8 and (in_email or m.group(1).lower() not in ("date", "sent")):
            header, value = m.group(1).lower(), m.group(2).strip()
            in_email = True  # a 'Date:' line counts as an email header only after From, To or Subject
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
        if signing_off and re.fullmatch(r"\s*[-=_*~]{3,}\s*", line):
            signing_off = False  # a rule under the sign-off: the invoice itself follows the covering note
            continue
        if signing_off:
            if (
                not _ROLE_WORDS.fullmatch(line.strip())
                and re.search(r"[^\W\d_]{2}", line)
                and not re.match(r"^\s*\d", line)
            ):
                reader.candidates.setdefault("vendor_signature", line.strip())
                if org := _organization(line):
                    reader.candidates.setdefault("vendor_signature_company", org)
            continue
        m = re.match(r"^\s*invoice\s*#\s*(\S+)\s*$", line, re.I)
        if m and "invoice_number" not in reader.seen:
            reader.assign("invoice_number", m.group(1), "")
            continue
        if re.match(r"^\s*(?:credit\s+(?:memo|note)|gutschrift)\b", line, re.I):
            reader.b.inv.document_type = "credit_memo"
        reader.row(_split_line(line), line)
    return _finish_text(reader, text)


def _is_letterhead(line: str) -> bool:
    """A company name standing alone: not a greeting, a label or a row of column headings."""
    cells = [c for c in _split_line(line) if c]
    return (
        bool(_LETTERHEAD.fullmatch(line.strip()))
        and not re.match(r"(?:hi|hello|dear|good (?:morning|afternoon))\b", line.strip(), re.I)
        and _label_name(line.strip().rstrip(":")) is None
        and not any(_column_role(c) for c in cells[1:])
    )


def _finish_text(reader: _Reader, text: str) -> Invoice:
    reader.flush_item()
    b, c = reader.b, reader.candidates
    first = next((ln.strip().strip('"') for ln in text.split("\n") if re.search(r"\w", ln)), "")  # past a banner rule
    if _is_letterhead(first):  # the name printed at the top of the page
        c.setdefault("vendor_top", first)
    if b.inv.vendor_name is None:
        vendor = (
            c.get("vendor_signature_company")
            or c.get("vendor_signature")
            or c.get("vendor_name")
            or c.get("vendor_letterhead")
            or c.get("vendor_top")
            or b.inv.payee  # with no other name on the invoice, the party it asks us to pay
        )
        if vendor:
            b.text("vendor_name", vendor)
            b.inv.confidence["vendor_name"] = 0.8
    if b.inv.invoice_number is None and c.get("invoice_number"):
        b.text("invoice_number", c["invoice_number"], norm.invoice_number)
    if "invoice_date" not in b.raw_dates and c.get("invoice_date_unlabelled"):
        b.date("invoice_date", c["invoice_date_unlabelled"])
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
