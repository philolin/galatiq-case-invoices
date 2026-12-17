"""Turn printed strings into typed values. Every repair is reported, never silent."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from .domain import Correction

# Letters that OCR confuses with digits, only when they sit inside a numeric token.
_OCR_DIGIT = {"O": "0", "o": "0", "l": "1", "I": "1"}
_OCR_RE = re.compile(r"(?<=[\d.,])[OolI](?=[\d.,]|\b)|(?<![A-Za-z])[Oo](?=[\d])")


def fix_ocr(text: str) -> tuple[str, bool]:
    fixed = _OCR_RE.sub(lambda m: _OCR_DIGIT[m.group()], text)
    return fixed, fixed != text


def ocr_value(field: str, raw: str, corrections: list[Correction]) -> str:
    fixed, changed = fix_ocr(raw)
    if changed:
        corrections.append(Correction(field=field, raw=raw.strip(), corrected=fixed.strip()))
    return fixed


def money(raw: object) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        return Decimal(str(raw)).quantize(Decimal("0.01"))
    s = str(raw).strip()
    if not s:
        return None
    negative = bool(re.search(r"^\(.*\)$|-\s*[\d.,]|[\d.,]\s*-$|\bCR\b", s, re.I))
    num = re.sub(r"[^\d.,]", "", s)
    if not re.search(r"\d", num):
        return None
    if "," in num and "." in num:
        decimal_comma = num.rfind(",") > num.rfind(".")  # 1.234,56 vs 1,234.56
    else:
        decimal_comma = bool(re.search(r",\d{1,2}$", num))  # 500,00 vs 1,234
    num = num.replace(".", "").replace(",", ".") if decimal_comma else num.replace(",", "")
    try:
        value = Decimal(num).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return -value if negative else value


def quantity(raw: object) -> Decimal | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    m = re.fullmatch(r"[x×]?\s*(-?\d+(?:\.\d+)?)", s)
    return Decimal(m.group(1)) if m else None


def rate(raw: object) -> Decimal | None:
    if raw is None or str(raw).strip() == "":
        return None
    s = str(raw).strip()
    pct = s.endswith("%")
    try:
        value = Decimal(s.rstrip("%").strip())
    except InvalidOperation:
        return None
    return value / 100 if pct or value > 1 else value


_DATE_FORMATS = ["%Y-%m-%d", "%Y/%m/%d", "%m/%d/%Y", "%d-%b-%Y", "%d %b %Y", "%b %d %Y", "%b %d, %Y",
                 "%B %d %Y", "%B %d, %Y", "%d %B %Y", "%d-%B-%Y", "%m-%d-%Y", "%d.%m.%Y"]


def parse_date(raw: str | None) -> date | None:
    if raw is None:
        return None
    s = re.sub(r"\s+", " ", str(raw).strip().rstrip("."))
    if not s:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m and int(m.group(1)) > 12:  # day-first only when month-first is impossible
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    return None


def invoice_number(raw: str | None) -> str | None:
    """'INV 1012', '#INV-1010', '1002' -> 'INV-1012', 'INV-1010', 'INV-1002'."""
    if raw is None:
        return None
    s = str(raw).strip().lstrip("#").strip()
    m = re.fullmatch(r"([A-Za-z]{1,5})?[\s\-#_]*(\d[\d\-]*[A-Za-z]?)", s)
    if not m:
        return s or None
    prefix = (m.group(1) or "INV").upper()
    number = m.group(2)
    if number.isdigit():
        number = str(int(number))  # INV-01004 and INV-1004 are the same obligation
    return f"{prefix}-{number}"


def sku(description: str) -> tuple[str, str | None]:
    """'Widget A (rush order)' -> ('WidgetA', 'rush order'). Catalog matching happens in validation."""
    note = None
    m = re.search(r"\(([^)]*)\)", description)
    if m:
        note = m.group(1).strip()
        description = description[: m.start()] + description[m.end():]
    parts = re.split(r"\s+[-–—]\s+", description.strip(), maxsplit=1)  # 'WidgetA - backorder'
    if len(parts) == 2:
        description, note = parts[0], note or parts[1].strip()
    return re.sub(r"[\s\-_]+", "", description.strip()), note


def payment_terms(raw: str | None) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    s = str(raw).strip()
    m = re.search(r"net\s*(\d+)", s, re.I)
    if m:
        return f"Net {int(m.group(1))}"
    if re.search(r"immediate|on receipt|upon receipt|cod\b", s, re.I):
        return "Immediate"
    return s


def net_days(terms: str | None) -> int | None:
    if terms is None:
        return None
    if terms == "Immediate":
        return 0
    m = re.fullmatch(r"Net (\d+)", terms)
    return int(m.group(1)) if m else None


_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}


def currency(raw: str | None, text: str = "") -> str | None:
    if raw and str(raw).strip():
        s = str(raw).strip().upper()
        return _CURRENCY_SYMBOLS.get(s, s)
    m = re.search(r"\b(USD|EUR|GBP|CAD|JPY|CHF|AUD|MXN)\b", text)
    if m:
        return m.group(1)
    for symbol, code in _CURRENCY_SYMBOLS.items():
        if symbol in text:
            return code
    return None


def vendor_key(name: str | None) -> str:
    """Comparison key: case, punctuation and legal suffixes removed."""
    if not name:
        return ""
    s = re.sub(r"[^a-z0-9 ]", " ", name.lower())
    s = re.sub(r"\b(inc|llc|ltd|co|corp|corporation|company|limited|gmbh|plc)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()
