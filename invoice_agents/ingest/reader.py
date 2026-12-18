"""The text reader: turns rows of cells into header fields, line items and summary amounts."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .. import normalize as norm
from .builder import _Builder
from .labels import _DATE_TEXT, _ROLE_WORDS, _SUMMARY, _TITLE_NUMBER, _column_role, _label_name


@dataclass
class _Reader:
    b: _Builder
    seen: set[str] = field(default_factory=set)
    table: list[str | None] | None = None
    header_spans: list[tuple[int, int]] | None = None  # where each heading sits on a fixed-width header line
    pending_fields: list[str | None] | None = None
    pending_item: dict[str, str] | None = None  # a table row with a description and no numbers yet
    pending_block: str | None = None
    prose_carry: str = ""  # a sentence that ends 'payable only to', its name on the next line
    table_charges: list[tuple[str, str]] = field(
        default_factory=list
    )  # (label word, amount) read inside the table  # 'Remit To:' alone on its line: the name is on the next line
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
        for k, cell in enumerate(nonempty):  # 'Invoice RC-77     20 April 2026': a date printed with no label
            if (
                re.fullmatch(_DATE_TEXT, cell)
                and not (k and nonempty[k - 1].endswith(":"))
                and not self.b.inv.line_items
            ):
                self.candidates.setdefault("invoice_date_unlabelled", cell)
        block, self.pending_block = self.pending_block, None
        if block and len(nonempty) == 1 and block not in self.seen:
            self.assign(block, nonempty[0], "")
            return
        if (
            len(nonempty) == 1
            and nonempty[0].endswith(":")
            and _label_name(nonempty[0][:-1]) in ("payee", "vendor_name")
        ):
            self.pending_block = _label_name(nonempty[0][:-1])
            return
        roles = [_column_role(c) for c in cells]
        known = [r for r in roles if r]
        amounts = {"quantity", "amount", "unit_price"} & set(known)
        if (  # column headings; an accounting export adds columns of its own ('Type', 'Memo') beside them
            "description" in known
            and amounts
            and (
                len(known) >= len(nonempty) - 1
                or (
                    len(amounts) >= 2
                    and len(known) * 2 >= len(nonempty)
                    and not any(c.endswith(":") or re.search(r"\d", c) for c in nonempty)
                )
            )
        ):
            self.table, self.pending_fields = roles, None
            self.header_spans = _spans(line, cells)
            return
        names = [_label_name(c) for c in nonempty]
        if (  # a row of headings over a row of values; a heading we do not know ('Customer ID') is skipped
            len(nonempty) >= 2
            and not any(c.endswith(":") or re.search(r"\d", c) for c in nonempty)
            and sum(n not in ("ignore", None) for n in names) >= max(1, names.count(None) * 2)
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
            j, values = i + 1, list[str]()
            while j < len(cells) and not (cells[j].endswith(":") and _label_name(cells[j].rstrip(":"))):
                if (  # 'TERMS   Net 30   DUE DATE   04/09/2026': labels with no colons, side by side
                    values
                    and not label.endswith(":")
                    and j + 1 < len(cells)
                    and not re.search(r"\d", cells[j])
                    and _label_name(cells[j]) not in (None, "ignore")
                ):
                    break
                if cells[j]:
                    values.append(cells[j])
                j += 1
            if name is None or not values or (self.table is not None and name not in _SUMMARY | {"ignore"}):
                return handled
            if name in ("total", "subtotal", "tax"):
                self.end_table()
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

    def end_table(self) -> None:
        self.flush_item()
        self.table = None

    def flush_item(self) -> None:
        if self.pending_item is not None:
            values, self.pending_item = self.pending_item, None
            self._add_item(values)

    def assign(self, name: str, value: str, label: str) -> None:
        b, value = self.b, value.strip()
        if name in ("total", "subtotal", "tax", "shipping", "discount") and (m := _AMOUNT_THEN_WORDS.match(value)):
            value = m.group(1)  # '$2,250.00, due net 30.'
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
            charge = ((re.findall(r"[a-z]+", label.lower()) or [""])[0], re.sub(r"[^\d.,]", "", value))
            if self.table is not None:
                self.table_charges.append(charge)
            elif charge in self.table_charges:  # 'freight 120.00' in the table and again under the subtotal
                self.table_charges.remove(charge)
                return
            b.add_charge(value)
        elif name == "line_tax":
            if b.inv.line_items:
                b.inv.line_items[-1].tax = b.amount(value)
        elif name == "discount":
            b.add_discount(value)
        elif name in self.seen:
            return
        elif name == "due_date" and not re.search(r"\d", value) and _TERMS_WORDS.search(value):
            if "payment_terms" not in self.seen:  # 'Payment Due: upon receipt' gives terms, not a date
                self.assign("payment_terms", value, "")
            return
        elif name in ("invoice_date", "due_date"):
            if (m := re.match(rf"({_DATE_TEXT})\s+(?!\()\S", value)) and not norm.parse_date(value):
                value = m.group(1)  # 'March 3, 2026 Terms Net 30': the date, not the fields printed after it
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
            self._due_in(value)  # 'Terms: Net 15 (due 08/27/2026)'

        elif name == "currency":
            b.text(name, value, lambda s: norm.currency(s))
        elif name == "document_type":
            if re.search(r"credit", value, re.I):
                b.inv.document_type = "credit_memo"
        elif name == "payee":
            if re.match(r"(?:[A-Z]{3}\s?|US\$\s?)?[$€£]\s?\d|\d[\d,]*\.\d\d\b", value):
                self.assign("total", value, label)  # 'Please remit: $4,500.00' asks for an amount, not a payee
                return
            if not re.match(r"[^\W\d_]", value):
                return  # a street address, not a name
            b.text(name, re.split(r",\s*(?:\d|P\.?\s?O\.?\s+Box\b)|\s{2,}", value, flags=re.I)[0])
        elif name == "vendor_name":
            b.text(name, _ROLE_WORDS.sub("", re.sub(r"<[^>]*>", "", value)).strip(" ,-"))
        else:
            b.text(name, value)
        self.seen.add(name)

    def _inline_item(self, cells: list[str]) -> bool:
        """A line item whose cells carry their own labels.

        For example 'WB-200    qty: 3    unit price: $500.00    amount: $1,500.00', or with the item labelled too."""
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
        if "description" in labelled and not any(bare):  # 'Item: WidgetA   Qty: 6   Unit: $250.00'
            bare = [labelled["description"]]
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
            values = {}
            for r, c in zip(roles, cells, strict=False):
                if r and c:
                    values.setdefault(r, c)  # with a part number and a description, the part number names the item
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
        has_numbers = {"quantity", "unit_price", "amount"} & values.keys()
        desc = values.get("description")
        if self.pending_item is not None and has_numbers and (not desc or re.fullmatch(r"\(.*\)", desc)):
            values = {**self.pending_item, **values, "description": self.pending_item["description"]}
            self.pending_item = None  # an item printed over two lines: its name, then its numbers
            desc = values["description"]
        self.flush_item()
        if (
            not desc
            or not re.search(r"[^\W\d_]", desc)
            or _label_name(desc.rstrip(":")) in ("total", "subtotal", "tax")
        ):
            return False
        if not has_numbers:
            self.pending_item = values
            return True
        return self._add_item(values)

    def _add_item(self, values: dict[str, str]) -> bool:
        desc = values["description"]
        charge = values.get("amount") or values.get("unit_price")
        if norm.line_kind(desc) == "charge" and charge and values.get("quantity") in (None, "1"):
            self.assign("shipping", charge, desc)  # a freight row in the item table is a charge, not goods
            return True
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

    def _due_in(self, text: str) -> None:
        """A due date written into a sentence: 'due 20 May 2026', 'i.e. by March 11, 2026', 'please pay by ...'."""
        if "due_date" not in self.seen and (m := _DUE_SENTENCE.search(text)):
            self.assign("due_date", m.group(1), "")

    def _prose_fields(self, line: str) -> None:
        carry, self.prose_carry = self.prose_carry, line if _PAYEE_LEAD_AT_END.search(line) else ""
        if carry:
            line = carry + " " + line.strip()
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
        self._due_in(line)
        if "payment_terms" not in self.seen and (m := _TERMS_SENTENCE.search(line)):
            self.assign("payment_terms", m.group(0), "")
        if (
            "payee" not in self.seen
            and (
                m := re.search(
                    _PAYEE_LEAD + r"\s+([A-Z][\w&.,' -]{2,60}?)(?:[.;]|\s+at\b|\s+using\b|$)",
                    line,
                    re.I,
                )
            )
            and not re.match(r"\d", m.group(1))
        ):
            self.assign("payee", m.group(1), "")
        if "payee" not in self.seen and (
            m := re.search(  # a notice of assignment: the debt was sold, and only the buyer may be paid
                r"(?i:\b(?:has|have)\s+been\s+(?:sold\s+and\s+)?assigned\s+to)\s+([A-Z][\w&.,' -]{2,60}?)(?:[.;]|$)",
                line,
            )
        ):
            self.assign("payee", m.group(1), "")
        if "amount_in_words" not in self.seen and (
            m := re.search(
                r"\b(?:the sum of|amount in words)\s*:?\s*([a-z][a-z -]+(?:dollars?)?(?: and [\w/ -]+)?)", line, re.I
            )
        ):
            self.assign("amount_in_words", m.group(1), "")


# Words that put a party to be paid after them: 'payable to', 'payable only to', 'remit all payments to'.
_PAYEE_LEAD = (
    r"\b(?:payable\s+(?:only\s+|solely\s+|exclusively\s+|directly\s+)?to"
    r"|remit\s+(?:all\s+)?(?:payments?\s+|funds\s+)?(?:only\s+)?to|pay\s+to\s+the\s+order\s+of)"
)
_PAYEE_LEAD_AT_END = re.compile(_PAYEE_LEAD + r"\s*:?\s*$", re.I)

_AMOUNT_THEN_WORDS = re.compile(r"^((?:[A-Z]{3}\s?|US\$\s?)?[$€£]?\s?\(?-?\d[\d.,]*\d\)?)[,;.]\s+[A-Za-z]")


_DUE_SENTENCE = re.compile(
    rf"\b(?:due|pay|payment|payable)\b(?:[^;\n]{{0,60}}?\b(?:by|on or before|before|no later than)|\s+(?:on|date is)"
    rf"|\s+within\s+\d{{1,3}}\s+days)?:?\s+\(?({_DATE_TEXT})",
    re.I,
)


_TERMS_WORDS = re.compile(r"\b(?:on|upon) receipt\b|\bimmediate(?:ly)?\b|\bcod\b|\bcash on delivery\b", re.I)


_TERMS_SENTENCE = re.compile(
    r"\b(?:due|payable)\s+(?:in full\s+)?within\s+\d{1,3}\s+(?:calendar\s+)?days\b"
    r"|\b(?:due|payable)\s+(?:up)?on\s+receipt\b",
    re.I,
)


_NUM = r"-?(?:[A-Z]{3}\s?|US\$\s?|C\$\s?)?[$€£]?\s?\(?-?[\d,.]*[\dOolI][\d,.OolI]*\)?"


_DESC = r"[A-Za-z][\w ()\-–./&#]*?"


_ITEM_PATTERNS = [
    re.compile(
        rf"^\s*(?:[-•*]\s+)?(?P<desc>{_DESC})\s+qty:?\s*(?P<qty>-?[\d,]+)\s+(?:unit\s*price:?\s*|@\s*)(?P<price>{_NUM})"
        rf"(?:\s*(?:ea|each))?(?:\s*=\s*(?P<amount>{_NUM}))?\s*$",
        re.I,
    ),
    re.compile(  # 'WidgetB x4 500.00', 'WidgetB x 4 @ 500.00 = 2,000.00'
        rf"^\s*(?:[-•*]\s+)?(?P<desc>{_DESC})\s+[x×]\s*(?P<qty>\d+)\s+(?:@\s*)?(?P<price>{_NUM})"
        rf"(?:\s*(?:ea|each))?(?:\s*=\s*(?P<amount>{_NUM}))?\s*$",
        re.I,
    ),
    re.compile(  # 'WidgetB ..... 9 pcs x $500.00 ..... $4,500.00' (dot leaders read as '='), 'WidgetA - 5 @ $250.00'
        rf"^\s*(?:[-•*]\s+)?(?P<desc>{_DESC})(?:\s*[=–-]\s*|\s+)(?P<qty>\d+)\s*(?:(?:pcs?|pieces|units?|ea)\.?)?\s*"
        rf"[x×@]\s*(?P<price>{_NUM})(?:\s*(?:ea|each))?(?:\s*=\s*(?P<amount>{_NUM}))?\s*$",
        re.I,
    ),
    re.compile(  # '3 x WidgetA @ 250.00', '- 3 GadgetX units at $750.00 each ..... $2,250.00', '5 units of X at $2'
        rf"^\s*(?:[-•*]\s+)?(?P<qty>-?\d+)\s*(?:[x×]\s*|(?:units?|pcs?|pieces)\s+of\s+)?(?P<desc>{_DESC})"
        rf"\s*(?:@|\bat\b)\s*(?P<price>{_NUM})"
        rf"(?:\s*(?:ea|each|/ea|per unit))?"
        rf"(?:\s*,?\s*(?:less|minus|disc(?:ount)?\.?:?)\s+(?P<discount>\d+(?:\.\d+)?\s*%|{_NUM})"
        r"(?:\s+(?:off|discount))?)?"
        rf"(?:\s*(?:=|,?\s*total)\s*(?P<amount>{_NUM}))?(?:\s*\((?P<note>[^)]*)\))?\s*$",
        re.I,
    ),
    re.compile(  # 'WidgetA, qty 5, $250.00 each, $1,250.00'
        rf"^\s*(?:[-•*]\s+)?(?P<desc>[A-Za-z][\w \-–./&#]*?),\s*(?:qty|quantity)\s*:?\s*(?P<qty>\d+),\s*"
        rf"(?:(?:at|@)\s*)?(?P<price>{_NUM})(?:\s*(?:ea|each))?(?:,\s*(?:total\s*)?(?P<amount>{_NUM}))?\s*$",
        re.I,
    ),
    re.compile(  # 'WidgetB (qty 2) ...... $1,000.00', 'WidgetB (2 @ $500.00) $1,000.00'
        rf"^\s*(?:[-•*]\s+)?(?P<desc>[A-Za-z][\w \-–./&#]*?)\s*\((?:qty|quantity)?:?\s*(?P<qty>\d+)"
        rf"(?:\s*(?:pcs?|units?))?(?:\s*(?:@|x|at)\s*(?P<price>{_NUM})(?:\s*(?:ea|each))?)?\)\s*=?\s*(?P<amount>{_NUM})\s*$",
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
