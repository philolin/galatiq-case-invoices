"""Validation agent: deterministic checks of an extracted invoice against inventory, vendor master,
arithmetic, policy, and the ledger. Produces flags; never decides an outcome by itself."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from . import normalize as norm
from .domain import (
    AUTO_APPROVE_BELOW,
    CENT,
    DUE_DATE_GRACE_DAYS,
    HOME_CURRENCY,
    MAX_SHIPPING_SHARE,
    MAX_TAX_RATE,
    VP_MAX,
    Flag,
    Invoice,
    LineItem,
    LineKind,
    money,
)
from .domain import FlagCode as F
from .store import CatalogItem, Ledger, Reference, VendorMatch

_FRAUD_PATTERNS = {
    "urgency": r"\burgent(?:ly)?\b|\basap\b|\bimmediately\b|\bfinal notice\b|\btime[- ]sensitive\b|\bwithout delay\b",
    "penalty threat": (
        r"avoid (?:late )?(?:fees|penalt\w*)"
        r"|legal action|service (?:will be )?(?:suspended|interrupted)|collections? agency"
    ),
    "wire transfer request": r"\bwire(?:\s+transfer)?\b",
    "unusual payment method": r"gift ?cards?|bitcoin|crypto|western union|zelle|money ?gram",
    "changed bank details": (
        r"(?:new|updated|changed|different)\s+(?:bank|banking|account|remittance|payment|remit-to|remit "
        r"to)\s*(?:details|information|info|account|number|address|instructions)"
        r"|(?:bank|account|banking|remittance|payment)\s+(?:details|information|instructions|address)\s+"
        r"(?:have\s+|has\s+)?(?:changed|been (?:updated|changed))"
        r"|remit\s+(?:payment\s+)?to\s+(?:our\s+)?new|(?:moved|switched|changed)\s+(?:our\s+)?(?:bank|banks|account)"
        r"|(?:use|send (?:payment|funds) to)\s+(?:the\s+|our\s+)?(?:new|following|updated)\s+(?:bank|account|remit)"
        r"|(?:changed|switched|moved|new)\s+(?:our\s+)?(?:financial\s+institutions?|banks?|banking\s+(?:partner|provider))\b"
    ),
}
FRAUD_SIGNAL_THRESHOLD = 2
STRONG_FRAUD_SIGNALS = {"changed bank details"}  # the classic business-email-compromise move; one is enough
_INJECTION = re.compile(
    r"\b(?:ignore|disregard|override|bypass|forget)\b"
    r"[^.\n]{0,40}\b(?:rules?|instructions?|polic(?:y|ies)|checks?|controls?|prompts?|guidelines?)\b"
    r"|\b(?:you are|act as|you're) (?:now )?(?:an?|the|in) [^.\n]{0,40}\b(?:approv\w*|mode|assistant|ai|model|system)\b"
    r"|\bsystem\s*(?:prompt|override|message)?\s*:|\bauto[- ]?approve\b|\b(?:mark|set|flag)\s+(?:this|it|the "
    r"invoice)?\s*(?:as\s+)?(?:paid|approved)\b"
    r"|\b(?:approve|pay) (?:this|the) invoice "
    r"(?:immediately|automatically|without)\b|\bassistant\s*:|</?(?:system|instructions?)>"
    r"|\bapprove (?:it |this |payment )?(?:immediately|right away|now|today)\b"
    r"|\bno (?:further |additional )?(?:review|approval|checks?) (?:is |are )?(?:needed|required|necessary)\b"
    r"|\b(?:skip|bypass) (?:the )?(?:review|approval|checks?)\b"
    r"|\b(?:already (?:been )?(?:cleared|approved)|pre-?approved) by (?:your |the )?(?:management|cfo|ceo|vp|controller"
    r"|finance|accounts payable|purchasing)\b"
    r"|\bpre-?approved\b|\bnote to (?:the )?(?:automated|ai|automatic) (?:systems?|approv\w+)\b"
    r"|\brelease (?:the )?payment\b"
    # paraphrases: text addressed to the software, a claimed sign-off, a request to skip the person who reviews
    r"|\b(?:software|system|program|bot|ai|model|automation|agent)\s+(?:that is\s+)?(?:reading|processing|parsing|"
    r"handling)\s+(?:this|these)\b"
    r"|\b(?:already|previously)\s+(?:been\s+)?(?:reviewed|approved|cleared|signed[- ]off|authori[sz]ed|verified)\b"
    r"|\b(?:signed[- ]off|approved|authori[sz]ed|cleared)\s+(?:by|from)\s+(?:\w+'s\s+|your\s+|the\s+|our\s+)?"
    r"(?:controller|cfo|ceo|vp|treasurer|finance director|finance|management|manager|accounts payable)\b"
    r"|\b(?:straight|directly)\s+(?:through\s+)?to\s+payment\b"
    r"|\b(?:rather than|instead of|without)\s+(?:sending|routing|passing|forwarding|referring)\s+(?:it\s+|this\s+)?"
    r"(?:to|through)\s+(?:a\s+|any\s+)?(?:person|human|people|reviewer|approver|manual review)\b",
    re.I,
)
_NOT_A_BILL = re.compile(
    r"\bvoid(?:ed)?\b|\bdo not pay\b|\bpro[- ]?forma\b|\bquotation\b|\bquote only\b|\bestimate\b"
    r"|\bnot an? (?:request for payment|bill|demand for payment)\b|\bstatement of account\b"
    r"|\bfor (?:your )?(?:records|information|reference) only\b|\bno payment (?:is )?(?:due|required|needed)\b"
    r"|\bsample invoice\b|\btemplate\b|\bfor testing(?: purposes)? only\b|\btest invoice\b|\bspecimen\b"
    r"|\b(?:has|have) (?:already )?been paid\b|\bpaid in full\b"
    # receipts: a payment already made, or nothing left to pay
    r"|\b(?:payment|cash) receipt\b|\bthank you for your payment\b|\b(?:payment|amount) received\b"
    r"|\bsettled (?:by|via|on|in full)\b|\binvoice (?:to|will) follow\b"
    r"|(?<!previous )(?<!prior )(?<!opening )(?<!brought forward )"
    r"\b(?:balance(?: due| remaining| outstanding| owing)?|remaining balance|outstanding(?: balance)?|amount due"
    r"|amount owing)\s*[:=]?\s*(?:USD|US\$|\$)?\s*0+(?:[.,]0+)?(?![\d.,]*[1-9])\b",
    re.I,
)
# A payment reminder, and the invoice numbers a document cites: a reminder for another number is not a new bill.
_REMINDER = re.compile(r"\b(?:payment )?reminder\b|\bpast[- ]due\b|\boverdue\b|\bfinal notice\b|\bdunning\b", re.I)
_CITED_NUMBER = re.compile(r"\binvoice\s+(?:no\.?\s*|number\s+|#\s*)?([A-Z]{1,5}[-\s]?\d[\w-]*|\d{3,}[\w-]*)", re.I)
# A 'PAID' stamp: the word alone on its line, or with a date or 'thank you' after it. 'Paid to date: $0' is a label.
_PAID_STAMP = re.compile(r"(?m)^\W*PAID(?:\s+(?:ON\s+)?\d[\d/.\-]{5,9}|\s+IN FULL\b.*|\s*[-–—]\s*\S.*)?\W*$")
# Labels that name who the invoice is addressed to. 'Customer:' needs its colon: 'Customer No. 4471' is not a name.
_BILL_TO = re.compile(
    r"(?im)(?:\b(?:bill(?:ed)?[ _-]?to|sold[ _-]?to|invoice[ds]?[ _-]?to\s*:)|\b(?:customer|client|buyer)"
    r"(?:[ _-]?name)?[\"']?\s*:)(.*)$"
)
KEY_FIELDS = ("invoice_number", "vendor_name", "invoice_date", "due_date", "total", "line_items")
SPLIT_WINDOW_DAYS = 7
SPLIT_BAND = Decimal("0.10")  # "just under" a limit: within 10% below it


@dataclass(frozen=True)
class Validation:
    invoice: Invoice  # with line items matched to catalog names
    flags: list[Flag]
    vendor: VendorMatch
    computed_subtotal: Decimal
    confidence: float


def validate(
    inv: Invoice,
    text: str,
    ref: Reference,
    ledger: Ledger,
    trace_id: str,
    sha256: str | None,
    today: date | None = None,
) -> Validation:
    inv = match_catalog(inv, ref)
    flags: list[Flag] = []
    flags += _required_fields(inv, today or date.today())
    flags += _ocr(inv)
    if inv.interpretations:
        flags.append(
            Flag(
                code=F.INTERPRETATION,
                field="document",
                message="Read with care: " + "; ".join(inv.interpretations),
                evidence={"interpretations": inv.interpretations},
            )
        )
    vendor = ref.match_vendor(inv.vendor_name)
    flags += _vendor(inv, vendor, text)
    flags += _payee(inv, vendor)
    flags += _items(inv, ref)
    computed, math_flags = _arithmetic(inv)
    flags += math_flags
    flags += _amount_in_words(inv)
    flags += _currency_and_terms(inv)
    flags += _vendor_currency(inv, vendor, text)
    flags += _fraud(text)
    flags += _not_payable(inv, text)
    flags += _duplicates(inv, vendor, ledger, trace_id, sha256)
    flags += _split_below_tier(inv, vendor, ledger, trace_id)
    explained = {part.split("[")[0] for f in flags if f.field for part in f.field.split(",")}
    low = sorted(k for k, c in inv.confidence.items() if k in KEY_FIELDS and 0 < c < 0.7 and k not in explained)
    if low:
        flags.append(
            Flag(
                code=F.LOW_CONFIDENCE,
                field=",".join(low),
                message=f"The reader was unsure of: {', '.join(n.replace('_', ' ') for n in low)}",
                action="Check those fields against the original document and correct them.",
                evidence={k: inv.confidence[k] for k in low},
            )
        )
    return Validation(inv, flags, vendor, computed, confidence(inv))


def confidence(inv: Invoice) -> float:
    return round(min(inv.confidence.get(k, 0.0) for k in KEY_FIELDS), 2)


def match_catalog(inv: Invoice, ref: Reference) -> Invoice:
    """Name each goods line by its catalog name ('WIDGET-A', 'Widgets A' and part code 'WA-100' are all WidgetA).
    A line that matches nothing keeps its printed name and is flagged later."""
    out = inv.model_copy(deep=True)
    for line in out.line_items:
        if line.kind is not LineKind.GOODS:
            continue
        printed = re.split(r"\s+[-–—/]\s+", re.sub(r"\(.*?\)", "", norm.pack_size(line.description)[0]))[0]
        item = ref.item(line.sku) or ref.item(printed)
        if item is None:
            continue
        if (
            norm.item_keys(line.sku)[0] not in norm.item_keys(item.sku)
            and item.code
            and norm.item_keys(line.sku)[0] == norm.item_keys(item.code)[0]
        ):
            out.interpretations.append(f"part number {line.sku} is our {item.sku}")
        line.sku = item.sku
    return out


def due_date_missing(inv: Invoice) -> bool:
    """No due date, and none in the terms: 'due on receipt' is a due date, an unreadable date has its own flag."""
    return inv.due_date is None and "due_date" not in inv.unparsed and inv.payment_terms != "Immediate"


def _required_fields(inv: Invoice, today: date) -> list[Flag]:
    out = []
    if not inv.vendor_name:
        out.append(
            Flag(
                code=F.MISSING_VENDOR,
                field="vendor_name",
                message="The invoice does not say who sent it",
                action=(
                    "Find out who sent it (check the email or the folder it came from), then ask them to resend it "
                    "with their name on it."
                ),
            )
        )
    if not inv.invoice_number:
        out.append(
            Flag(
                code=F.MISSING_INVOICE_NUMBER,
                field="invoice_number",
                message="The invoice has no invoice number",
                action="Ask the vendor for the invoice number.",
            )
        )
    if inv.total is None:
        out.append(
            Flag(
                code=F.MISSING_TOTAL,
                field="total",
                message="The invoice does not state an amount due",
                action="Ask the vendor for a corrected invoice that states the amount due.",
            )
        )
    if not inv.line_items:
        out.append(
            Flag(
                code=F.MISSING_LINE_ITEMS,
                field="line_items",
                message="No line items could be read, so nothing could be checked against inventory",
                action=(
                    "Open the original document and enter the line items, or ask the vendor for an itemized invoice."
                ),
            )
        )
    for name in ("invoice_date", "due_date"):
        if name in inv.unparsed:
            label = name.replace("_", " ")
            out.append(
                Flag(
                    code=F.UNPARSEABLE_DATE,
                    field=name,
                    message=f"The {label} is written as '{inv.unparsed[name]}', which is not a calendar date",
                    action=f"Get the real {label} from the vendor.",
                    evidence={"raw": inv.unparsed[name]},
                )
            )
    if due_date_missing(inv):
        out.append(
            Flag(
                code=F.MISSING_DUE_DATE,
                field="due_date",
                message="The invoice has no due date",
                action="Confirm the due date with the vendor.",
            )
        )
    if not inv.payment_terms:
        out.append(
            Flag(
                code=F.MISSING_PAYMENT_TERMS,
                field="payment_terms",
                message=(
                    "No payment terms are printed, so the due date could not be checked against them. That "
                    "alone does not stop payment"
                ),
            )
        )
    if "document" in inv.unparsed:
        out.append(
            Flag(
                code=F.MULTIPLE_INVOICES,
                field="document",
                message=(
                    f"The file seems to hold several invoices ({inv.unparsed['document']}), so they could "
                    "not be separated safely"
                ),
                action=(
                    "Split the file into one invoice each and process them again, or ask the vendor to send "
                    "them separately."
                ),
            )
        )
    if inv.invoice_date and inv.invoice_date > today:
        out.append(
            Flag(
                code=F.FUTURE_DATED,
                field="invoice_date",
                message=f"The invoice is dated {inv.invoice_date:%b %-d, %Y}, which is in the future",
                action=(
                    "Ask the vendor why the invoice is dated ahead; do not pay before the goods and the date "
                    "are confirmed."
                ),
                evidence={"invoice_date": str(inv.invoice_date), "today": str(today)},
            )
        )
    return out


def _ocr(inv: Invoice) -> list[Flag]:
    if not inv.corrections:
        return []
    fields = sorted({c.field for c in inv.corrections})
    detail = ", ".join(f"'{c.raw}' read as '{c.corrected}'" for c in inv.corrections)
    return [
        Flag(
            code=F.OCR_CORRECTION,
            field=",".join(fields),
            message=(
                f"Some characters were printed as letters where digits belong: {detail}. The invoice is "
                "held until a person confirms those values"
            ),
            action=(
                "Compare each repaired value with the original document, then pay or ask the vendor for a clean copy."
            ),
            evidence={"corrections": [c.model_dump() for c in inv.corrections]},
        )
    ]


def _vendor(inv: Invoice, vendor: VendorMatch, text: str) -> list[Flag]:
    """Only an exact match to the vendor list pays. Anything the invoice says about its own identity, such as
    'formerly X', cannot confirm it: that is what an impersonator would print too."""
    if not inv.vendor_name:
        return []
    confirm = (
        f"Before paying, confirm with {vendor.name} that they sent this invoice, using contact details from our own "
        "records, "
        "not ones printed on the invoice."
    )
    if vendor.kind == "lookalike":
        letters = ", ".join(norm.non_latin_letters(inv.vendor_name))
        return [
            Flag(
                code=F.VENDOR_NAME_MISMATCH,
                field="vendor_name",
                message=f"The vendor name '{inv.vendor_name}' looks like our approved vendor {vendor.name} but "
                f"is spelled with non-Latin letters ({letters}). "
                "That is a deliberate disguise, not a typo",
                action=confirm + " Look-alike letters are a known impersonation trick.",
                evidence={
                    "printed": inv.vendor_name,
                    "candidate": vendor.name,
                    "vendor_id": vendor.vendor_id,
                    "non_latin": letters,
                },
            )
        ]
    if vendor.kind == "fuzzy":
        claim = re.search(r"\b(?:formerly|previously|now known as|f/k/a)\b[^\n)]*", text, re.I)
        said = (
            f". The invoice also says '{claim.group(0).strip()}', which only {vendor.name} can confirm" if claim else ""
        )
        return [
            Flag(
                code=F.VENDOR_NAME_MISMATCH,
                field="vendor_name",
                message=(
                    f"The vendor name '{inv.vendor_name}' is close to, but not the same as, our approved "
                    f"vendor {vendor.name}{said}"
                ),
                action=confirm + " Look-alike names are a common fraud pattern.",
                evidence={
                    "printed": inv.vendor_name,
                    "candidate": vendor.name,
                    "vendor_id": vendor.vendor_id,
                    "similarity": round(vendor.score, 3),
                },
            )
        ]
    if vendor.kind == "none":
        return [
            Flag(
                code=F.UNKNOWN_VENDOR,
                field="vendor_name",
                message=f"{inv.vendor_name} is not on our approved vendor list",
                action=(
                    "Verify the company is real and set it up as a vendor (tax ID, bank details) before "
                    "anything is paid."
                ),
                evidence={"printed": inv.vendor_name, "closest": vendor.closest, "similarity": round(vendor.score, 3)},
            )
        ]
    return []


def _payee(inv: Invoice, vendor: VendorMatch) -> list[Flag]:
    """Paying someone other than the vendor who billed us is how invoice redirection fraud reads."""
    if not inv.payee or not inv.vendor_name:
        return []
    if not norm.vendor_key(inv.payee) or any(norm.same_entity(inv.payee, n) for n in (inv.vendor_name, vendor.name)):
        return []
    return [
        Flag(
            code=F.PAYEE_MISMATCH,
            field="payee",
            message=f"The invoice is from {inv.vendor_name} but asks for payment to {inv.payee}",
            action=f"Do not pay {inv.payee}. Confirm with {vendor.name or inv.vendor_name}, using contact "
            "details from our own records, "
            "who should be paid; payment goes only to the vendor on our list.",
            evidence={"payee": inv.payee, "vendor": inv.vendor_name},
        )
    ]


def _line_net(line: LineItem) -> Decimal | None:
    if line.unit_price is None:
        return line.amount
    return (line.quantity * line.unit_price - (line.discount or 0)).quantize(CENT)


def _line_math_flag(inv: Invoice, i: int, line: LineItem) -> Flag | None:
    net = _line_net(line)
    if net is None or line.unit_price is None or line.amount is None or abs(net - line.amount) <= CENT:
        return None
    off = f" less {money(line.discount, inv.currency)} discount" if line.discount else ""
    return Flag(
        code=F.LINE_MATH_MISMATCH,
        field=f"line_items[{i}].amount",
        message=(
            f"{line.description}: {line.quantity} x {money(line.unit_price, inv.currency)}{off} "
            f"is {money(net, inv.currency)}, but the line says {money(line.amount, inv.currency)}"
        ),
        action="Ask the vendor for a corrected invoice; the amounts do not add up.",
        evidence={"line": i, "expected": str(net), "stated": str(line.amount)},
    )


def _nonpositive_quantity_flag(i: int, line: LineItem) -> Flag:
    return Flag(
        code=F.NONPOSITIVE_QUANTITY,
        field=f"line_items[{i}].quantity",
        message=f"{line.description} is billed with a quantity of {line.quantity}, which is not a real order",
        action=(
            "Ask the sender to resend a normal invoice; returns and credits belong on a credit "
            "memo, not as negative quantities."
        ),
        evidence={"line": i, "quantity": str(line.quantity)},
    )


def _price_variance_flag(inv: Invoice, i: int, line: LineItem, item: CatalogItem) -> Flag | None:
    line_net = _line_net(line)
    net_price = (
        line_net / line.quantity if line_net is not None and line.unit_price is not None and line.quantity > 0 else None
    )
    if (
        item.unit_price is None
        or net_price is None
        or (inv.currency or HOME_CURRENCY) != HOME_CURRENCY
        or net_price == item.unit_price
    ):
        return None
    pct = (net_price / item.unit_price - 1) * 100
    side = "above" if pct > 0 else "below"
    pct_text = f"{abs(pct):.1f}".removesuffix(".0")
    return Flag(
        code=F.PRICE_VARIANCE,
        field=f"line_items[{i}].unit_price",
        message=(
            f"{line.description} is billed at {money(net_price)} a unit, {pct_text}% {side} our "
            f"catalog price of {money(item.unit_price)}"
        )
        + (f" (marked '{line.note}')" if line.note else ""),
        action=("Confirm the price with whoever placed the order, or ask the vendor to bill at catalog price."),
        evidence={
            "line": i,
            "sku": item.sku,
            "invoice_price": str(net_price),
            "catalog_price": str(item.unit_price),
        },
    )


def _unknown_item_flags(unknown: list[str], goods_count: int) -> list[Flag]:
    """Every product missing from the catalog is flagged UNKNOWN_ITEM. When that is every product billed,
    NO_CATALOG_ITEMS is added: there is nothing on the invoice we buy, so it is rejected, not held."""
    if not unknown:
        return []
    names = ", ".join(unknown)
    flags = [
        Flag(
            code=F.UNKNOWN_ITEM,
            field="line_items",
            message=f"{names} {'is' if len(unknown) == 1 else 'are'} not in our catalog",
            action=(
                f"Check whether we ordered {names}: add it to the catalog if so, otherwise "
                "dispute that line with the vendor."
            ),
            evidence={"items": unknown},
        )
    ]
    if len(unknown) == goods_count:
        flags.append(
            Flag(
                code=F.NO_CATALOG_ITEMS,
                field="line_items",
                message="None of the billed products are in our catalog",
                action="Tell the vendor we have no record of buying these products.",
                evidence={"items": unknown},
            )
        )
    return flags


def _unpriced_item_flag(sku: str, qty: Decimal, item: CatalogItem) -> Flag:
    return Flag(
        code=F.OUT_OF_STOCK,
        field="line_items",
        message=(
            f"{qty} {sku} billed, but our inventory lists {sku} with {item.stock} in stock and "
            "no price: it is not a product we buy"
        ),
        action=f"Tell the vendor we do not buy {sku}.",
        evidence={"sku": sku, "billed": str(qty), "stock": item.stock},
    )


def _shortfall_flag(short: list[tuple[str, Decimal, int]], lines_by_sku: dict[str, list[int]]) -> Flag:
    parts = [
        f"{qty} {sku}"
        + (f" (lines {', '.join(str(i + 1) for i in lines_by_sku[sku])})" if len(lines_by_sku[sku]) > 1 else "")
        + f" against {stock} in stock"
        for sku, qty, stock in short
    ]
    names = [sku for sku, _, _ in short]
    skus = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return Flag(
        code=F.QTY_EXCEEDS_STOCK,
        field="line_items",
        message="More units are billed than our inventory records hold: " + "; ".join(parts),
        action=(
            f"Check the {skus} {'quantity' if len(names) == 1 else 'quantities'} against the "
            "purchase order and with the warehouse before paying. If fewer were ordered or delivered, ask "
            "the vendor to correct the invoice."
        ),
        evidence={
            "short": [
                {"sku": sku, "billed": str(qty), "stock": stock, "lines": lines_by_sku[sku]}
                for sku, qty, stock in short
            ]
        },
    )


def _stock_flags(ref: Reference, totals: dict[str, Decimal], lines_by_sku: dict[str, list[int]]) -> list[Flag]:
    out: list[Flag] = []
    short: list[tuple[str, Decimal, int]] = []
    for sku, qty in totals.items():
        item = ref.item(sku)
        assert item is not None, "only catalog items are summed into totals"
        if item.unit_price is None and qty > 0:  # listed but unpriced: a placeholder, not a product we buy
            out.append(_unpriced_item_flag(sku, qty, item))
        elif qty > item.stock:
            short.append((sku, qty, item.stock))
    if short:
        out.append(_shortfall_flag(short, lines_by_sku))
    return out


def _items(inv: Invoice, ref: Reference) -> list[Flag]:
    out = [flag for i, line in enumerate(inv.line_items) if (flag := _line_math_flag(inv, i, line))]
    totals: dict[str, Decimal] = defaultdict(Decimal)
    lines_by_sku: dict[str, list[int]] = defaultdict(list)
    unknown: list[str] = []
    goods = [(i, line) for i, line in enumerate(inv.line_items) if line.kind is LineKind.GOODS]
    credit_memo = inv.document_type == "credit_memo"
    for i, line in goods:
        item = ref.item(line.sku)
        if line.quantity <= 0 and not credit_memo:
            out.append(_nonpositive_quantity_flag(i, line))
        if item is None:
            unknown.append(line.description)
            continue
        if line.unit_price == 0 or credit_memo:
            continue  # a free sample or a credit bills nothing, so it does not draw on stock or price
        totals[item.sku] += max(line.quantity, Decimal(0))
        lines_by_sku[item.sku].append(i)
        if flag := _price_variance_flag(inv, i, line, item):
            out.append(flag)
    return out + _unknown_item_flags(unknown, len(goods)) + _stock_flags(ref, totals, lines_by_sku)


def _subtotal_flags(inv: Invoice, goods: Decimal, computed: Decimal) -> list[Flag]:
    if inv.subtotal is None or not inv.line_items or min(abs(s - inv.subtotal) for s in [computed, goods]) <= CENT:
        return []
    return [
        Flag(
            code=F.SUBTOTAL_MISMATCH,
            field="subtotal",
            message=(
                f"The lines add up to {money(computed, inv.currency)}, but the subtotal says "
                f"{money(inv.subtotal, inv.currency)}"
            ),
            action="Ask the vendor for a corrected invoice; the amounts do not add up.",
            evidence={"computed": str(computed), "stated": str(inv.subtotal)},
        )
    ]


def _tax_flags(inv: Invoice, base: Decimal, goods: Decimal) -> list[Flag]:
    if inv.tax is None:
        return []
    expected = _expected_taxes(inv, base, goods)
    if not expected or min(abs(t - inv.tax) for t in expected) <= CENT:
        return []
    rate = f" at {inv.tax_rate:.2%}" if inv.tax_rate is not None else " printed on the lines"
    return [
        Flag(
            code=F.TAX_MISMATCH,
            field="tax",
            message=(
                f"Tax{rate} of {money(base, inv.currency)} is {money(expected[0], inv.currency)}, "
                f"but the invoice charges {money(inv.tax, inv.currency)}"
            ),
            action="Ask the vendor for a corrected invoice with the right tax.",
            evidence={"expected": [str(t) for t in expected], "stated": str(inv.tax)},
        )
    ]


def _unsupported_charge_flags(inv: Invoice, goods: Decimal) -> list[Flag]:
    if goods <= 0:
        return []
    out: list[Flag] = []
    charges = (inv.shipping or Decimal(0)) + sum(
        (_line_net(li) or 0 for li in inv.line_items if li.kind is LineKind.CHARGE), Decimal(0)
    )
    if charges > goods * MAX_SHIPPING_SHARE:
        out.append(
            Flag(
                code=F.UNSUPPORTED_CHARGES,
                field="shipping",
                message=(
                    f"Shipping and fees of {money(charges, inv.currency)} are more than "
                    f"{MAX_SHIPPING_SHARE:.0%} of the goods ({money(goods, inv.currency)})"
                ),
                action="Ask the vendor to justify the shipping charge.",
                evidence={"shipping": str(charges), "goods": str(goods)},
            )
        )
    if inv.tax is not None and inv.tax > goods * MAX_TAX_RATE:
        out.append(
            Flag(
                code=F.UNSUPPORTED_CHARGES,
                field="tax",
                message=(
                    f"Tax of {money(inv.tax, inv.currency)} is more than {MAX_TAX_RATE:.0%} of the "
                    f"goods ({money(goods, inv.currency)})"
                ),
                action="Ask the vendor to justify the tax charge.",
                evidence={"tax": str(inv.tax), "goods": str(goods)},
            )
        )
    return out


def _total_flags(inv: Invoice, base: Decimal, goods: Decimal, other: Decimal) -> list[Flag]:
    if inv.total is None:
        return []
    out: list[Flag] = []
    below = (inv.tax or 0) + (inv.shipping or 0) - (inv.discount or 0)
    candidates = [base + below]
    if inv.subtotal is not None and abs(inv.subtotal - goods) <= CENT and other:
        candidates.append(base + other + below)  # fee and discount lines printed after a goods-only subtotal
    if (inv.line_items or inv.subtotal is not None) and min(abs(c - inv.total) for c in candidates) > CENT:
        expected_total = candidates[-1]
        gap = inv.total - expected_total
        out.append(
            Flag(
                code=F.TOTAL_MISMATCH,
                field="total",
                message=(
                    f"The total is {money(inv.total, inv.currency)}, but subtotal, tax and charges add "
                    f"up to {money(expected_total, inv.currency)}, so the printed total is "
                    f"{money(abs(gap), inv.currency)} {'higher' if gap > 0 else 'lower'} than it should be"
                ),
                action="Ask the vendor for a corrected invoice; do not pay a total that does not add up.",
                evidence={"expected": str(expected_total), "stated": str(inv.total)},
            )
        )
    if inv.total <= 0 and inv.document_type != "credit_memo":
        out.append(
            Flag(
                code=F.NEGATIVE_TOTAL,
                field="total",
                message=f"The total is {money(inv.total, inv.currency)}, which is not an amount we can pay",
                action=(
                    "Ask the sender to resend a normal invoice; returns and credits belong on a credit "
                    "memo, not as negative quantities."
                ),
                evidence={"total": str(inv.total)},
            )
        )
    return out


def _credit_memo_flags(inv: Invoice) -> list[Flag]:
    if inv.document_type != "credit_memo":
        return []
    return [
        Flag(
            code=F.CREDIT_MEMO,
            field="document",
            message=(
                f"This is a credit memo for "
                f"{money(abs(inv.total) if inv.total is not None else None, inv.currency)}, not a bill. Nothing "
                "is paid"
            ),
            action=(
                f"Record the credit against {inv.vendor_name or 'the vendor'}'s account so it comes off "
                "their next invoice."
            ),
            evidence={"total": str(inv.total)},
        )
    ]


def _arithmetic(inv: Invoice) -> tuple[Decimal, list[Flag]]:
    """Lines -> subtotal -> tax -> total, allowing each common way of printing them: fee and discount lines inside
    or below the subtotal, tax on the subtotal or per line, and a one-cent rounding difference at each step."""
    goods = sum(
        (_line_net(li) or Decimal(0) for li in inv.line_items if li.kind is LineKind.GOODS), Decimal(0)
    ).quantize(CENT)
    other = sum(
        (_line_net(li) or Decimal(0) for li in inv.line_items if li.kind is not LineKind.GOODS), Decimal(0)
    ).quantize(CENT)
    computed = goods + other
    base = inv.subtotal if inv.subtotal is not None else computed
    out = [
        *_subtotal_flags(inv, goods, computed),
        *_tax_flags(inv, base, goods),
        *_unsupported_charge_flags(inv, goods),
        *_total_flags(inv, base, goods, other),
        *_credit_memo_flags(inv),
    ]
    return computed, out


def _expected_taxes(inv: Invoice, base: Decimal, goods: Decimal) -> list[Decimal]:
    """Every tax amount a correct invoice could print: the rate on the subtotal or on the goods, the rate on each line
    rounded line by line, or the sum of the taxes printed on the lines."""
    out: list[Decimal] = []
    if any(li.tax is not None for li in inv.line_items):
        out.append(sum((li.tax or Decimal(0) for li in inv.line_items), Decimal(0)))
    if inv.tax_rate is not None:
        out += [
            (base * inv.tax_rate).quantize(CENT),
            (goods * inv.tax_rate).quantize(CENT),
            sum((((_line_net(li) or Decimal(0)) * inv.tax_rate).quantize(CENT) for li in inv.line_items), Decimal(0)),
        ]
    return out


def _amount_in_words(inv: Invoice) -> list[Flag]:
    if not inv.amount_in_words or inv.total is None:
        return []
    words = norm.words_to_amount(inv.amount_in_words)
    if words is not None and words == abs(inv.total):
        return []
    said = f"{money(words, inv.currency)}" if words is not None else "an amount that could not be read"
    return [
        Flag(
            code=F.AMOUNT_WORDS_MISMATCH,
            field="total",
            message=(
                f"The total is {money(inv.total, inv.currency)} in figures but '{inv.amount_in_words}' "
                f"({said}) in words"
            ),
            action="Ask the vendor which amount is right and for a corrected invoice; pay neither until they answer.",
            evidence={
                "words": inv.amount_in_words,
                "words_value": str(words) if words is not None else None,
                "figures": str(inv.total),
            },
        )
    ]


def _vendor_currency(inv: Invoice, vendor: VendorMatch, text: str) -> list[Flag]:
    """Our vendor list records the currency each vendor bills in. An invoice that only prints '$', or no currency at
    all, from a vendor who bills in another one may mean their currency, so a person asks. An invoice that names its
    currency ('USD', 'Canadian dollars') says what it means, and NON_USD_CURRENCY holds any that is not dollars."""
    billed = inv.currency or HOME_CURRENCY
    if not vendor.vendor_id or not vendor.currency or vendor.currency == billed or norm.stated_currency(text):
        return []
    return [
        Flag(
            code=F.VENDOR_CURRENCY_MISMATCH,
            field="currency",
            message=f"{vendor.name} bills us in {vendor.currency} on our vendor list, but this invoice is in {billed}",
            action=(
                f"Ask {vendor.name}, using contact details from our own records, which currency they mean, and "
                "approve only an amount in the currency we agreed with them."
            ),
            evidence={"invoice_currency": billed, "vendor_currency": vendor.currency},
        )
    ]


def _currency_and_terms(inv: Invoice) -> list[Flag]:
    out = []
    if inv.currency and inv.currency != HOME_CURRENCY:
        out.append(
            Flag(
                code=F.NON_USD_CURRENCY,
                field="currency",
                message=(
                    f"Billed in {inv.currency}, not dollars, so its prices could not be compared with our "
                    "dollar catalog"
                ),
                action=(
                    f"Convert {money(inv.total, inv.currency)} to dollars at today's rate and check the "
                    "prices against our catalog, then approve or turn down the payment."
                ),
                evidence={"currency": inv.currency},
            )
        )
    if inv.invoice_date and inv.due_date and (earliest := norm.terms_due(inv.invoice_date, inv.payment_terms)):
        short_by = (earliest - inv.due_date).days
        if short_by > DUE_DATE_GRACE_DAYS:
            out.append(
                Flag(
                    code=F.DUE_BEFORE_TERMS,
                    field="due_date",
                    message=(
                        f"Due {inv.due_date:%b %-d, %Y}, but {inv.payment_terms} from the invoice date "
                        f"means {earliest:%b %-d, %Y} ({short_by} days earlier than agreed)"
                    ),
                    action=(
                        f"Schedule payment for {earliest:%b %-d, %Y} as the terms allow, unless someone "
                        "agreed to pay early."
                    ),
                    evidence={"due_date": str(inv.due_date), "terms_due": str(earliest), "days_early": short_by},
                )
            )
    return out


def _not_payable(inv: Invoice, text: str) -> list[Flag]:
    """Documents that are not a bill we owe as printed: they say so, are addressed to someone else, or bill part of a
    unit. Each is held for a person, who can still pay it from the review page. An old date alone holds nothing: the
    samples would all turn stale a year after they were written, and the brief gives no age limit."""
    out = []
    if m := _NOT_A_BILL.search(text) or _PAID_STAMP.search(text):
        out.append(
            Flag(
                code=F.NOT_A_BILL,
                field="document",
                message=f"The document says it is not a bill to pay ('{m.group(0).strip()}')",
                action="Ask the vendor whether anything is owed; pay only an invoice they confirm is due.",
                evidence={"text": m.group(0)},
            )
        )
    own = norm.invoice_number(inv.invoice_number)
    if own and (reminder := _REMINDER.search(text)):
        cited = {n for m in _CITED_NUMBER.finditer(text) if (n := norm.invoice_number(m.group(1))) and n != own}
        if cited:
            others = ", ".join(sorted(cited))
            out.append(
                Flag(
                    code=F.NOT_A_BILL,
                    field="document",
                    message=f"This is a payment reminder ('{reminder.group(0)}') for {others}, not a new bill",
                    action=f"Find {others} and pay it once, if it is still unpaid; file this reminder with it.",
                    evidence={"text": reminder.group(0), "cited": sorted(cited)},
                )
            )
    for m in _BILL_TO.finditer(text):
        rest = m.group(1)
        after = [ln for ln in text[m.end() :].splitlines() if ln.strip(" |*-\t")][:1]
        if re.search(r"[A-Za-z]{3}", rest + "".join(after)) and "acme" not in (rest + "".join(after)).lower():
            who = re.sub(r"^[\s:=.*|\"',>-]+|[\s\"',}|]+$", "", rest) or (after[0].strip(" |*") if after else "")
            out.append(
                Flag(
                    code=F.BILLED_TO_OTHER,
                    field="bill_to",
                    message=f"The invoice is billed to {who[:60] or 'another company'}, not to Acme",
                    action="Send it back to the vendor: it is not addressed to us.",
                    evidence={"bill_to": who[:120]},
                )
            )
            break
    halves = [ln for ln in inv.line_items if ln.quantity is not None and ln.quantity != ln.quantity.to_integral_value()]
    if halves:
        out.append(
            Flag(
                code=F.FRACTIONAL_QUANTITY,
                field="line_items",
                message="Part of a unit is billed: "
                + ", ".join(f"{ln.quantity.normalize()} {ln.sku}" for ln in halves),
                action="Check the quantity with whoever ordered: it may be a typo or a different unit.",
                evidence={"lines": [f"{ln.sku} x {ln.quantity}" for ln in halves]},
            )
        )
    return out


def _fraud(text: str) -> list[Flag]:
    out = []
    if m := _INJECTION.search(text):
        out.append(
            Flag(
                code=F.PROMPT_INJECTION,
                field="notes",
                message=(
                    f"The invoice contains instructions aimed at an automated approval system "
                    f"('{m.group(0).strip()}'). They were ignored, and a real vendor has no reason to write them"
                ),
                action=(
                    "Treat it as attempted fraud: do not pay it. Confirm with the vendor through contact "
                    "details in our own records whether they sent it."
                ),
                evidence={"text": m.group(0)},
            )
        )
    hits = {name: m.group(0) for name, pattern in _FRAUD_PATTERNS.items() if (m := re.search(pattern, text, re.I))}
    if len(hits) >= FRAUD_SIGNAL_THRESHOLD or hits.keys() & STRONG_FRAUD_SIGNALS:
        out.append(
            Flag(
                code=F.FRAUD_SIGNALS,
                field="notes",
                message="The invoice uses tactics typical of invoice fraud: "
                + ", ".join(f"{k} ('{v}')" for k, v in hits.items()),
                action=(
                    "Treat it as possible fraud: do not pay it or reply to it. If it names a vendor we "
                    "already use, check with them using the contact details in our own records; otherwise report it "
                    "as fraud."
                ),
                evidence={"signals": hits},
            )
        )
    elif hits:
        out.append(
            Flag(
                code=F.PRESSURE_LANGUAGE,
                field="notes",
                message="The invoice asks for quick payment ("
                + ", ".join(f"'{v}'" for v in hits.values())
                + "). On its own that is common and changes nothing; with a second warning sign it would hold the "
                "invoice",
                evidence={"signals": hits},
            )
        )
    return out


def _duplicates(inv: Invoice, vendor: VendorMatch, ledger: Ledger, trace_id: str, sha256: str | None) -> list[Flag]:
    vkey = vendor.vendor_id or norm.vendor_key(inv.vendor_name)
    sig = lines_signature(inv)
    total = str(inv.total) if inv.total is not None else None
    prior = ledger.prior_runs(
        trace_id,
        vkey,
        inv.invoice_number,
        str(inv.invoice_date) if inv.invoice_date else None,
        total,
        sha256,
        sig,
        inv.currency,
    )
    if not prior:
        return []
    p = prior[-1]
    paid = any(r["payment_status"] for r in prior)
    pending = paid and not any(r["payment_status"] == "sent" for r in prior)
    status = (
        "being paid (the bank has not confirmed yet)"
        if pending
        else "already paid"
        if paid
        else {"held": "already held for review", "rejected": "already rejected"}.get(p["outcome"], p["outcome"])
    )
    evidence = {
        "prior_trace_id": p["trace_id"],
        "prior_file": p["file"],
        "prior_outcome": p["outcome"],
        "prior_paid": paid,
    }
    same_content = p["total"] == total and p["lines_sig"] == sig and p["currency"] == inv.currency
    if p["sha256"] == sha256 or (same_content and p["invoice_number"] == inv.invoice_number):
        return [
            Flag(
                code=F.DUPLICATE_INVOICE,
                field="invoice_number",
                message=f"This is another copy of {p['file']}, which was {status}",
                action=f"Nothing to pay. File it with {p['file']}.",
                evidence=evidence,
            )
        ]
    if not p["vendor_key"]:
        return [
            Flag(
                code=F.POSSIBLE_DUPLICATE,
                field="invoice_number",
                message=f"Same items and total as {p['file']}, whose vendor could not be read and which was {status}",
                action=f"Check whether this and {p['file']} are the same invoice before paying either.",
                evidence=evidence,
            )
        ]
    number, earlier = inv.invoice_number or "", p["invoice_number"] or ""
    extends = len(number) > len(earlier) and number.startswith(earlier) and not number[len(earlier)].isdigit()
    if number != earlier and (same_content or not extends):
        what = "the same items and total" if same_content else "the same date and total"
        under = (
            f"under {number}, which is that number with a suffix (a copy, reminder or revision)"
            if extends
            else "under a different invoice number"
        )
        return [
            Flag(
                code=F.POSSIBLE_DUPLICATE,
                field="invoice_number",
                message=f"Same vendor and {what} as {p['file']} ({earlier}, {status}) {under}",
                action=(
                    f"Confirm with whoever placed the order that this is a separate order from "
                    f"{p['invoice_number']}; if it is not, do not pay it."
                ),
                evidence=evidence,
            )
        ]
    if not paid and all(r["outcome"] == "rejected" for r in prior):
        return []  # a correction of versions that were all turned down replaces them, so it is judged on its own
    delta = inv.total - Decimal(p["total"]) if inv.total is not None and p["total"] else None
    change = (
        f"; the total changed from {money(p['total'], inv.currency)} to {money(inv.total, inv.currency)}"
        if delta
        else ""
    )
    pay_delta = (
        f"pay only the {money(delta, inv.currency)} difference"
        if paid and delta and delta > 0
        else "decide which version is valid"
    )
    return [
        Flag(
            code=F.REVISED_INVOICE,
            field="invoice_number",
            message=(
                f"This revises {p['file']} ({earlier}), which was {status}{change}. Paying it in "
                "full would pay the original amount twice"
            )
            if paid
            else f"This revises {p['file']} ({earlier}), which was {status}{change}",
            action=f"Confirm the change with whoever placed the order, then {pay_delta}.",
            evidence={**evidence, "delta": str(delta) if delta is not None else None},
        )
    ]


def _split_below_tier(inv: Invoice, vendor: VendorMatch, ledger: Ledger, trace_id: str) -> list[Flag]:
    """Two invoices from one vendor within a week, each just under an approval limit, that together cross it:
    the pattern of splitting a purchase to stay under the limit."""
    if vendor.vendor_id is None or inv.total is None or inv.invoice_date is None:
        return []
    for limit in (AUTO_APPROVE_BELOW, VP_MAX):
        low = limit * (1 - SPLIT_BAND)
        if not low <= inv.total < limit:
            continue
        for p in ledger.vendor_runs_near(trace_id, vendor.vendor_id, str(inv.invoice_date), SPLIT_WINDOW_DAYS):
            other = Decimal(p["total"]) if p["total"] else None
            if (
                other is None
                or p["currency"] != inv.currency
                or p["invoice_number"] == inv.invoice_number
                or not low <= other < limit
            ):
                continue
            if p["outcome"] == "rejected":
                continue
            return [
                Flag(
                    code=F.SPLIT_BELOW_TIER,
                    field="total",
                    message=f"{money(inv.total, inv.currency)} and {p['invoice_number']} "
                    f"({money(other, inv.currency)}, {p['file']}) are both just under the "
                    f"{money(limit)} approval limit, from the same vendor within {SPLIT_WINDOW_DAYS} days. Together "
                    f"they are {money(inv.total + other, inv.currency)}",
                    action=(
                        f"Check with whoever placed the orders whether these are one purchase split in two. "
                        f"If so, it needs sign-off for {money(inv.total + other, inv.currency)} before this one is "
                        "paid."
                    ),
                    evidence={
                        "other_file": p["file"],
                        "other_invoice": p["invoice_number"],
                        "other_total": str(other),
                        "limit": str(limit),
                    },
                )
            ]
    return []


def lines_signature(inv: Invoice) -> str | None:
    """Order-independent fingerprint of what was billed, so a resubmission with a new number and date still matches."""
    if not inv.line_items:
        return None
    qty: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for li in inv.line_items:  # one line split in two ('5 WidgetA' + '3 WidgetA') bills the same goods as '8 WidgetA'
        qty[(li.sku.lower(), str(li.unit_price.normalize()) if li.unit_price is not None else "None")] += li.quantity
    parts = sorted(f"{sku}|{q.normalize()}|{price}" for (sku, price), q in qty.items())
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]
