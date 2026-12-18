"""Turn printed strings into typed values. Every repair is reported, never silent."""

from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date, datetime, timedelta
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


# --- money ----------------------------------------------------------------------------------------


def money(raw: object, decimal_comma: bool = False) -> Decimal | None:
    """'1,234.56', '(80.00)', 'US$ 1,000', '-25' -> Decimal. With `decimal_comma` (the document writes 1.234,56) the
    roles of '.' and ',' swap. A lone separator followed by exactly three digits is a thousands separator either way,
    since no currency here has three decimal places."""
    if raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        return Decimal(str(raw)).quantize(Decimal("0.01"))
    s = str(raw).strip()
    if not s:
        return None
    negative = bool(re.search(r"^\(.*\)$|^-|-\s*(?:[A-Z]{0,3}[$€£]\s*)?[\d.,]|[\d.,]\s*-$|\bCR\b", s, re.I))
    num = re.sub(r"[^\d.,]", "", s)
    if not re.search(r"\d", num):
        return None
    if "," in num and "." in num:
        comma_is_decimal = num.rfind(",") > num.rfind(".")
    elif num.count(",") + num.count(".") == 1 and re.search(r"[.,]\d{3}$", num):
        comma_is_decimal = "." in num  # '1,234' and '1.234' are both 1234
    elif "," in num:
        comma_is_decimal = decimal_comma or bool(re.search(r",\d{1,2}$", num))
    else:
        comma_is_decimal = decimal_comma and num.count(".") > 1
    num = num.replace(".", "").replace(",", ".") if comma_is_decimal else num.replace(",", "")
    try:
        value = Decimal(num).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return -value if negative else value


def uses_decimal_comma(text: str) -> bool:
    """True when amounts are written 1.234,56.

    Some amount ends in a comma and two digits, and none in a point and two."""
    comma = re.search(r"(?<![\d.,])\d{1,3}(?:\.\d{3})*,\d{2}(?![\d.,])", text)
    point = re.search(r"(?<![\d.,])\d{1,3}(?:,\d{3})*\.\d{2}(?![\d.,])", text)
    return bool(comma) and not point


_UNITS = {
    w: i
    for i, w in enumerate(
        (
            "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
            "fifteen sixteen seventeen eighteen nineteen"
        ).split()
    )
}
_TENS = {
    w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "_"
}
_SCALES = {"hundred": 100, "thousand": 1000, "million": 1_000_000}


def words_to_amount(text: str | None) -> Decimal | None:
    """'Four thousand two hundred fifty dollars and 25/100' -> 4250.25. None when the words are not a number."""
    if not text:
        return None
    s = text.lower().replace("-", " ")
    cents = Decimal(0)
    if (m := re.search(r"(\d{1,2})\s*/\s*100", s)) or (m := re.search(r"\band\s+(\d{1,2})\s+cents?\b", s)):
        cents = Decimal(m.group(1)) / 100
        s = s[: m.start()]
    elif m := re.search(r"\band\s+([a-z ]+?)\s+cents?\b", s):
        c = _words_int(m.group(1))
        if c is None:
            return None
        cents = Decimal(c) / 100
        s = s[: m.start()]
    whole = _words_int(re.sub(r"\b(?:us|u\.s\.|dollars?|usd|only|and|no|exactly)\b|[^a-z ]", " ", s))
    return None if whole is None else (Decimal(whole) + cents).quantize(Decimal("0.01"))


def _words_int(s: str) -> int | None:
    total = current = 0
    seen = False
    for w in s.split():
        if w in _UNITS:
            current += _UNITS[w]
        elif w in _TENS:
            current += _TENS[w]
        elif w == "hundred":
            current = max(current, 1) * 100
        elif w in _SCALES:
            total += max(current, 1) * _SCALES[w]
            current = 0
        elif w in ("a",):
            continue
        else:
            return None
        seen = True
    return total + current if seen else None


def quantity(raw: object) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        return Decimal(str(raw))
    s = str(raw).strip().replace(",", "")
    m = re.fullmatch(r"[x×]?\s*(-?\d+(?:\.\d+)?)\s*(?:pcs?|units?|ea|each|x)?", s, re.I)
    if m:
        return Decimal(m.group(1))
    m = re.fullmatch(r"\((\d+(?:\.\d+)?)\)", s)  # a quantity printed in parentheses is negative, like an amount
    return -Decimal(m.group(1)) if m else None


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


# --- dates ----------------------------------------------------------------------------------------

_DATE_FORMATS = [
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%d-%b-%Y",
    "%d %b %Y",
    "%b %d %Y",
    "%b %d, %Y",
    "%B %d %Y",
    "%B %d, %Y",
    "%d %B %Y",
    "%d-%B-%Y",
    "%d %b, %Y",
    "%d %B, %Y",
    "%A, %B %d, %Y",
    "%a, %b %d, %Y",
    "%d-%b-%y",
    "%b %d, %y",
    "%d %b %y",
    "%Y%m%d",
]
_NUMERIC_DATE = re.compile(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})")


def parse_date(raw: str | None, order: str = "mdy") -> date | None:
    """A printed date to a calendar date. Numeric dates with the day and month both 12 or less follow `order`
    ('mdy' or 'dmy'); see date_order for how a document's order is settled. Two-digit years are 20xx."""
    if raw is None:
        return None
    s = re.sub(r"\s+", " ", str(raw).strip().rstrip("."))
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"\b(Sept)\.?(?=\s)", "Sep", s, flags=re.I)  # 'Sept 4, 2026'
    s = re.sub(r"\b([A-Za-z]{3})\.(?=\s)", r"\1", s)  # 'Oct. 4, 2026'
    s = re.sub(r"^(\d{4}-\d{2}-\d{2})[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?$", r"\1", s)
    if not s:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    m = _NUMERIC_DATE.fullmatch(s)
    if not m:
        return None
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    y = 2000 + y if y < 100 else y
    if s[m.end(1)] == "." and a <= 31:  # 15.03.2026 is day-first everywhere it is written
        order = "dmy"
    if a > 12:
        order = "dmy"
    elif b > 12:
        order = "mdy"
    month, day = (a, b) if order == "mdy" else (b, a)
    try:
        return date(y, month, day)
    except ValueError:
        return None


def date_order(raw_dates: list[str]) -> str | None:
    """'dmy' or 'mdy' when some numeric date on the document is unambiguous (a part above 12), else None."""
    for raw in raw_dates:
        m = re.search(rf"(?<![\d/.\-]){_NUMERIC_DATE.pattern}", raw or "")  # not the tail of 2026-04-01
        if m and int(m.group(1)) > 12:
            return "dmy"
        if m and int(m.group(2)) > 12:
            return "mdy"
    return None


def is_ambiguous_date(raw: str | None) -> bool:
    m = _NUMERIC_DATE.fullmatch((raw or "").strip())
    return m is not None and int(m.group(1)) <= 12 and int(m.group(2)) <= 12 and m.group(1) != m.group(2)


# --- identifiers, items, terms --------------------------------------------------------------------


def invoice_number(raw: str | None) -> str | None:
    """'INV 1012', '#INV-1010', '1002' -> 'INV-1012', 'INV-1010', 'INV-1002'."""
    if raw is None:
        return None
    s = str(raw).strip().lstrip("#").strip().rstrip(".,;")
    m = re.fullmatch(r"([A-Za-z]{1,5})?[\s\-#_]*(\d[\d\-]*[A-Za-z]?)", s)
    if not m:
        return s or None
    prefix = (m.group(1) or "INV").upper()
    number = m.group(2)
    if number.isdigit():
        number = str(int(number))  # INV-01004 and INV-1004 are the same obligation
    return f"{prefix}-{number}"


_PACK = re.compile(
    r"\(?\b(?:box|case|pack|pk|carton|bundle|set|bag)\s*(?:of|/|x)\s*(\d+)\b\)?"
    r"|\(?\b(\d+)\s*-?\s*(?:pack|pk|ct|count)\b\)?",
    re.I,
)


def pack_size(description: str) -> tuple[str, int | None]:
    """'WidgetA (box of 10)' -> ('WidgetA', 10). Units per pack as printed, or None."""
    m = _PACK.search(description)
    if not m:
        return description, None
    size = int(m.group(1) or m.group(2))
    rest = (description[: m.start()] + description[m.end() :]).strip(" -,/")
    return re.sub(r"\(\s*\)", "", rest).strip(), size if size > 1 else None


def sku(description: str) -> tuple[str, str | None]:
    """'Widget A (rush order)' -> ('WidgetA', 'rush order'). Catalog matching happens in validation."""
    note = None
    m = re.search(r"\(([^)]*)\)", description)
    if m:
        note = m.group(1).strip()
        description = description[: m.start()] + description[m.end() :]
    parts = re.split(r"\s+[-–—/]\s+", description.strip(), maxsplit=1)  # 'WidgetA - backorder'
    if len(parts) == 2:
        description, note = parts[0], note or parts[1].strip()
    return re.sub(r"[\s\-_]+", "", description.strip()), note


_UNIT_WORDS = {"unit", "units", "pc", "pcs", "piece", "pieces", "ea", "each", "std", "standard"}  # and the base grade


def item_keys(name: str) -> list[str]:
    """Catalog lookup keys for a printed item name, most literal first: 'Widgets B' -> ['widgetsb', 'widgetb'].
    Only case, spacing, punctuation and a plural 's' are ignored; nothing fuzzier."""
    s = unicodedata.normalize("NFKC", name).lower()
    tokens = re.findall(r"[a-z0-9]+", s)
    while len(tokens) > 1 and tokens[-1] in _UNIT_WORDS:  # 'GadgetX units', 'WidgetA std': not the name
        tokens.pop()
    if not tokens:
        return []
    exact = "".join(tokens)
    singular = "".join(t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t for t in tokens)
    keys = [exact, singular, exact[:-1] if exact.endswith("s") else exact]
    return list(dict.fromkeys(keys))


_CHARGE = re.compile(
    r"\b(?:shipping|freight|delivery|handling|postage|carriage|fuel surcharge|surcharge|s\s*&\s*h|fee|service "
    r"charge|insurance)\b",
    re.I,
)
_DISCOUNT = re.compile(r"\b(?:discount|rebate|credit|allowance|promo(?:tion)?)\b", re.I)


def line_kind(description: str) -> str:
    """'goods', 'charge' (shipping, fees) or 'discount', from the printed description alone."""
    if _DISCOUNT.search(description):
        return "discount"
    if _CHARGE.search(description):
        return "charge"
    return "goods"


def payment_terms(raw: str | None) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    s = str(raw).strip()
    m = re.search(r"net\s*(\d+)", s, re.I)
    if m:
        eom = re.search(r"\b(?:eom|end of (?:the )?month)\b", s, re.I)
        return f"Net {int(m.group(1))}" + (" EOM" if eom else "")
    m = re.search(  # 'payment is due within 30 days', '15 days net', '30 days'
        r"\bwithin\s+(\d{1,3})\s+(?:calendar\s+)?days\b|\b(\d{1,3})\s+days?\s+net\b|^(\d{1,3})\s+days?$", s, re.I
    )
    if m:
        return f"Net {int(next(g for g in m.groups() if g))}"
    if re.search(r"immediate|on receipt|upon receipt|cod\b|due now", s, re.I):
        return "Immediate"
    return s


def net_days(terms: str | None) -> int | None:
    if terms is None:
        return None
    if terms == "Immediate":
        return 0
    m = re.fullmatch(r"Net (\d+)", terms)
    return int(m.group(1)) if m else None


def terms_due(invoice_date: date, terms: str | None) -> date | None:
    """The earliest due date the terms allow: Net 30 is 30 days after the invoice date; Net 30 EOM is 30 days
    after the end of the invoice's month."""
    if terms is None:
        return None
    if m := re.fullmatch(r"Net (\d+) EOM", terms):
        month_end = invoice_date.replace(day=calendar.monthrange(invoice_date.year, invoice_date.month)[1])
        return month_end + timedelta(days=int(m.group(1)))
    days = net_days(terms)
    return None if days is None else invoice_date + timedelta(days=days)


_CURRENCY_SYMBOLS = {
    "US$": "USD",
    "U.S.$": "USD",
    "C$": "CAD",
    "CA$": "CAD",
    "CAN$": "CAD",
    "A$": "AUD",
    "AU$": "AUD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "$": "USD",
}
_CODES = r"USD|EUR|GBP|CAD|JPY|CHF|AUD|MXN|NZD|SEK|NOK|DKK|INR|CNY"


_CURRENCY_WORDS = {
    r"canadian dollars?": "CAD",
    r"australian dollars?": "AUD",
    r"new zealand dollars?": "NZD",
    r"(?:u\.?s\.?|united states|american) dollars?": "USD",
    r"mexican pesos?": "MXN",
    r"euros?": "EUR",
    r"(?:pounds? sterling|british pounds?)": "GBP",
    r"swiss francs?": "CHF",
    r"japanese yen": "JPY",
}


def stated_currency(text: str) -> str | None:
    """The currency the text names as a code ('USD') or in words ('Canadian dollars'); a bare symbol is not enough."""
    if m := re.search(rf"\b({_CODES})\b", text):
        return m.group(1)
    return next((code for words, code in _CURRENCY_WORDS.items() if re.search(rf"\b{words}\b", text, re.I)), None)


def currency(raw: str | None, text: str = "") -> str | None:
    """An explicit code wins over a currency named in words, and both win over a symbol: '$' printed on a CAD invoice
    is a Canadian dollar, and so is '$' on an invoice that says 'all amounts are in Canadian dollars'."""
    if raw and str(raw).strip():
        s = str(raw).strip().upper()
        if s in _CURRENCY_SYMBOLS:
            return _CURRENCY_SYMBOLS[s]
        m = re.search(rf"\b({_CODES})\b", s)
        return m.group(1) if m else s
    if stated := stated_currency(text):
        return stated
    for symbol, code in _CURRENCY_SYMBOLS.items():
        if symbol in text:
            return code
    return None


_LEGAL_FORMS = {
    "inc": "inc",
    "incorporated": "inc",
    "corp": "corp",
    "corporation": "corp",
    "co": "co",
    "company": "co",
    "ltd": "ltd",
    "limited": "ltd",
    "llc": "llc",
    "gmbh": "gmbh",
    "plc": "plc",
}


def legal_form(name: str | None) -> str | None:
    """The legal form a company name ends with ('Widgets LLC' -> 'llc', 'Gadgets Company' -> 'co'), or None.
    'Widgets Inc.' and 'Widgets LLC' are different legal entities, whatever their names share."""
    words = re.sub(r"[^\w ]|_", " ", unicodedata.normalize("NFKC", name or "").lower()).split()
    return _LEGAL_FORMS.get(words[-1]) if words else None


def same_entity(a: str | None, b: str | None) -> bool:
    """Same name and no conflicting legal form. A name printed without its form ('Widgets') still matches."""
    fa, fb = legal_form(a), legal_form(b)
    return bool(vendor_key(a)) and vendor_key(a) == vendor_key(b) and (fa is None or fb is None or fa == fb)


def vendor_key(name: str | None) -> str:
    """Comparison key: case, spacing, punctuation and legal suffixes removed. Non-Latin letters are kept as they are,
    so a look-alike 'Widgets Inс.' (Cyrillic с) never compares equal to 'Widgets Inc.'."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", name).lower()
    s = re.sub(r"[^\w ]|_", " ", s)
    s = re.sub(r"\b(inc|incorporated|llc|ltd|co|corp|corporation|company|limited|gmbh|plc)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


_CONFUSABLE = str.maketrans("аеорсухіјѕԁԛԝАВЕКМНОРСТХІЈЅ", "aeopcyxijsdqwABEKMHOPCTXIJS")


def latin_skeleton(name: str) -> str:
    """The name with Cyrillic and Greek look-alike letters replaced by the Latin letters they imitate."""
    return (
        unicodedata.normalize("NFKC", name)
        .translate(_CONFUSABLE)
        .translate(str.maketrans("οΟαΑεΕιΙκΚνΝρΡτΤυΥχΧ", "oOaAeEiIkKvNpPtTuYxX"))
    )


def non_latin_letters(name: str) -> list[str]:
    return [f"{ch} ({unicodedata.name(ch, 'unknown').title()})" for ch in name if ch.isalpha() and not ch.isascii()]
