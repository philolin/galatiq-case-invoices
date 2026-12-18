"""Core types and the AP policy tables.

Everything that decides money lives here or in validation.py and is plain code:
flag severities, approval tiers, and the precedence that turns flags into an outcome.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from pathlib import PurePath
from typing import Any

from pydantic import BaseModel, Field

CENT = Decimal("0.01")
AUTO_APPROVE_BELOW = Decimal("5000")
VP_MAX = Decimal("25000")
DUE_DATE_GRACE_DAYS = 3
HOME_CURRENCY = "USD"


class Severity(StrEnum):
    INFO = "info"  # worth showing the reviewer, changes nothing
    REVIEW = "review"  # a person can fix or confirm it: the invoice is held
    BLOCK = "block"  # the invoice should never be paid as sent: rejected


class FlagCode(StrEnum):
    UNREADABLE_DOCUMENT = "UNREADABLE_DOCUMENT"
    MISSING_VENDOR = "MISSING_VENDOR"
    MISSING_INVOICE_NUMBER = "MISSING_INVOICE_NUMBER"
    MISSING_TOTAL = "MISSING_TOTAL"
    MISSING_DUE_DATE = "MISSING_DUE_DATE"
    MISSING_PAYMENT_TERMS = "MISSING_PAYMENT_TERMS"
    UNPARSEABLE_DATE = "UNPARSEABLE_DATE"
    OCR_CORRECTION = "OCR_CORRECTION"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    UNKNOWN_VENDOR = "UNKNOWN_VENDOR"
    VENDOR_NAME_MISMATCH = "VENDOR_NAME_MISMATCH"
    UNKNOWN_ITEM = "UNKNOWN_ITEM"
    NO_CATALOG_ITEMS = "NO_CATALOG_ITEMS"
    OUT_OF_STOCK = "OUT_OF_STOCK"
    QTY_EXCEEDS_STOCK = "QTY_EXCEEDS_STOCK"
    NONPOSITIVE_QUANTITY = "NONPOSITIVE_QUANTITY"
    LINE_MATH_MISMATCH = "LINE_MATH_MISMATCH"
    SUBTOTAL_MISMATCH = "SUBTOTAL_MISMATCH"
    TAX_MISMATCH = "TAX_MISMATCH"
    TOTAL_MISMATCH = "TOTAL_MISMATCH"
    NEGATIVE_TOTAL = "NEGATIVE_TOTAL"
    PRICE_VARIANCE = "PRICE_VARIANCE"
    NON_USD_CURRENCY = "NON_USD_CURRENCY"
    DUE_BEFORE_TERMS = "DUE_BEFORE_TERMS"
    FRAUD_SIGNALS = "FRAUD_SIGNALS"
    DUPLICATE_INVOICE = "DUPLICATE_INVOICE"
    REVISED_INVOICE = "REVISED_INVOICE"
    POSSIBLE_DUPLICATE = "POSSIBLE_DUPLICATE"
    MISSING_LINE_ITEMS = "MISSING_LINE_ITEMS"
    UNSUPPORTED_CHARGES = "UNSUPPORTED_CHARGES"
    SUPERSEDED_BY_REVISION = "SUPERSEDED_BY_REVISION"
    INTERPRETATION = "INTERPRETATION"
    AMOUNT_WORDS_MISMATCH = "AMOUNT_WORDS_MISMATCH"
    CREDIT_MEMO = "CREDIT_MEMO"
    PAYEE_MISMATCH = "PAYEE_MISMATCH"
    PROMPT_INJECTION = "PROMPT_INJECTION"
    PRESSURE_LANGUAGE = "PRESSURE_LANGUAGE"
    SPLIT_BELOW_TIER = "SPLIT_BELOW_TIER"
    FUTURE_DATED = "FUTURE_DATED"
    UNGROUNDED_EXTRACTION = "UNGROUNDED_EXTRACTION"
    MULTIPLE_INVOICES = "MULTIPLE_INVOICES"
    INVENTORY_UNAVAILABLE = "INVENTORY_UNAVAILABLE"
    NOT_A_BILL = "NOT_A_BILL"
    BILLED_TO_OTHER = "BILLED_TO_OTHER"
    FRACTIONAL_QUANTITY = "FRACTIONAL_QUANTITY"
    PAYMENT_NOT_CONFIRMED = "PAYMENT_NOT_CONFIRMED"
    VENDOR_CURRENCY_MISMATCH = "VENDOR_CURRENCY_MISMATCH"


S = Severity
SEVERITY: dict[FlagCode, Severity] = {
    FlagCode.UNREADABLE_DOCUMENT: S.REVIEW,
    FlagCode.MISSING_VENDOR: S.REVIEW,
    FlagCode.MISSING_INVOICE_NUMBER: S.REVIEW,
    FlagCode.MISSING_TOTAL: S.REVIEW,
    FlagCode.MISSING_DUE_DATE: S.REVIEW,
    FlagCode.MISSING_PAYMENT_TERMS: S.INFO,
    FlagCode.UNPARSEABLE_DATE: S.REVIEW,
    # a letter printed where a digit belongs: a person compares the repaired value with the original
    FlagCode.OCR_CORRECTION: S.REVIEW,
    FlagCode.LOW_CONFIDENCE: S.REVIEW,
    FlagCode.UNKNOWN_VENDOR: S.REVIEW,
    FlagCode.VENDOR_NAME_MISMATCH: S.REVIEW,
    FlagCode.UNKNOWN_ITEM: S.REVIEW,
    FlagCode.NO_CATALOG_ITEMS: S.BLOCK,
    FlagCode.OUT_OF_STOCK: S.BLOCK,
    FlagCode.QTY_EXCEEDS_STOCK: S.REVIEW,
    FlagCode.NONPOSITIVE_QUANTITY: S.BLOCK,
    FlagCode.LINE_MATH_MISMATCH: S.REVIEW,
    FlagCode.SUBTOTAL_MISMATCH: S.REVIEW,
    FlagCode.TAX_MISMATCH: S.REVIEW,
    FlagCode.TOTAL_MISMATCH: S.REVIEW,
    FlagCode.NEGATIVE_TOTAL: S.BLOCK,
    FlagCode.PRICE_VARIANCE: S.REVIEW,
    FlagCode.NON_USD_CURRENCY: S.REVIEW,
    FlagCode.DUE_BEFORE_TERMS: S.REVIEW,
    FlagCode.FRAUD_SIGNALS: S.REVIEW,
    FlagCode.DUPLICATE_INVOICE: S.BLOCK,
    FlagCode.REVISED_INVOICE: S.REVIEW,
    # same goods and total under a new number: a repeat order or a renumbered copy
    FlagCode.POSSIBLE_DUPLICATE: S.REVIEW,
    FlagCode.MISSING_LINE_ITEMS: S.REVIEW,
    FlagCode.UNSUPPORTED_CHARGES: S.REVIEW,
    # a revised version of this invoice is in the same batch: pay neither until one is confirmed
    FlagCode.SUPERSEDED_BY_REVISION: S.REVIEW,
    # how an ambiguous printed value was read (pack size, date order, SKU code); the math checks confirm it
    FlagCode.INTERPRETATION: S.INFO,
    FlagCode.AMOUNT_WORDS_MISMATCH: S.REVIEW,
    FlagCode.CREDIT_MEMO: S.REVIEW,  # nothing to pay; accounts payable books the credit, which this system cannot do
    FlagCode.PAYEE_MISMATCH: S.REVIEW,
    FlagCode.PROMPT_INJECTION: S.REVIEW,
    FlagCode.PRESSURE_LANGUAGE: S.INFO,  # urgency alone; with a second warning sign it becomes FRAUD_SIGNALS
    FlagCode.SPLIT_BELOW_TIER: S.REVIEW,
    FlagCode.FUTURE_DATED: S.REVIEW,
    FlagCode.UNGROUNDED_EXTRACTION: S.REVIEW,
    FlagCode.MULTIPLE_INVOICES: S.REVIEW,
    FlagCode.INVENTORY_UNAVAILABLE: S.REVIEW,  # infrastructure, not the invoice: the next run decides it again
    FlagCode.PAYMENT_NOT_CONFIRMED: S.REVIEW,  # the bank did not confirm; the next run retries with the same key
    FlagCode.NOT_A_BILL: S.REVIEW,  # void, pro forma, quotation, statement, sample: says itself it is not to be paid
    FlagCode.BILLED_TO_OTHER: S.REVIEW,  # addressed to another company
    FlagCode.FRACTIONAL_QUANTITY: S.REVIEW,  # half a widget: a typo or a different unit
    FlagCode.VENDOR_CURRENCY_MISMATCH: S.REVIEW,  # not the currency our vendor list says this vendor bills in
}


class Team(StrEnum):
    """Who does a next step. Named for the reader of the results page, so the values are display text."""

    AP = "Accounts payable"
    PURCHASING = "Purchasing"
    TREASURY = "Treasury"
    SECURITY = "Security"


# Who acts on each rule's next step; accounts payable owns every rule not listed.
OWNER: dict[FlagCode, Team] = {
    FlagCode.UNKNOWN_ITEM: Team.PURCHASING,
    FlagCode.QTY_EXCEEDS_STOCK: Team.PURCHASING,
    FlagCode.PRICE_VARIANCE: Team.PURCHASING,
    FlagCode.REVISED_INVOICE: Team.PURCHASING,
    FlagCode.SUPERSEDED_BY_REVISION: Team.PURCHASING,
    FlagCode.POSSIBLE_DUPLICATE: Team.PURCHASING,
    FlagCode.NON_USD_CURRENCY: Team.TREASURY,
    FlagCode.FRAUD_SIGNALS: Team.SECURITY,
    FlagCode.VENDOR_NAME_MISMATCH: Team.SECURITY,
    FlagCode.PAYEE_MISMATCH: Team.SECURITY,
    FlagCode.PROMPT_INJECTION: Team.SECURITY,
    FlagCode.SPLIT_BELOW_TIER: Team.PURCHASING,
    FlagCode.PAYMENT_NOT_CONFIRMED: Team.TREASURY,
    FlagCode.FRACTIONAL_QUANTITY: Team.PURCHASING,
    FlagCode.VENDOR_CURRENCY_MISMATCH: Team.TREASURY,
}
# Holds caused by our own infrastructure rather than the invoice. Such a decision is not final: a later run
# over the same file decides it again instead of returning the earlier hold.
RETRYABLE = {FlagCode.INVENTORY_UNAVAILABLE, FlagCode.PAYMENT_NOT_CONFIRMED}
# When the extraction itself is in doubt, a blocking check may be wrong too, so a human decides.
UNCERTAIN_EXTRACTION = {
    FlagCode.UNREADABLE_DOCUMENT,
    FlagCode.MISSING_INVOICE_NUMBER,
    FlagCode.MISSING_TOTAL,
    FlagCode.MISSING_LINE_ITEMS,
    FlagCode.LOW_CONFIDENCE,
    FlagCode.UNGROUNDED_EXTRACTION,
    FlagCode.MULTIPLE_INVOICES,
}
# Printed figures that contradict the invoice's own figures. Only the vendor can fix them, with a corrected invoice.
VENDOR_MATH = {
    FlagCode.LINE_MATH_MISMATCH,
    FlagCode.SUBTOTAL_MISMATCH,
    FlagCode.TAX_MISMATCH,
    FlagCode.TOTAL_MISMATCH,
}
# Formats whose figures are read field by field, so a contradiction is on the invoice and not in our reading of it.
FIELD_BY_FIELD = {"csv", "json", "xml"}
# Anything that casts doubt on the figures, or could explain the gap, leaves a math error for a person to look at.
MATH_IN_DOUBT = UNCERTAIN_EXTRACTION | {
    FlagCode.OCR_CORRECTION,
    FlagCode.INTERPRETATION,
    FlagCode.CREDIT_MEMO,
    FlagCode.PRESSURE_LANGUAGE,
    FlagCode.FRAUD_SIGNALS,
    FlagCode.AMOUNT_WORDS_MISMATCH,
    FlagCode.UNSUPPORTED_CHARGES,
    FlagCode.POSSIBLE_DUPLICATE,
}
MAX_SHIPPING_SHARE = Decimal("0.10")
MAX_TAX_RATE = Decimal("0.15")


class Tier(StrEnum):
    AUTO = "auto"
    VP = "vp"
    CFO = "cfo"


class Outcome(StrEnum):
    PAID = "paid"
    REJECTED = "rejected"
    HELD = "held"


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    NEEDS_HUMAN = "needs_human"


VERDICT_OUTCOME = {Verdict.APPROVE: Outcome.PAID, Verdict.REJECT: Outcome.REJECTED, Verdict.NEEDS_HUMAN: Outcome.HELD}


class Correction(BaseModel):
    field: str
    raw: str
    corrected: str


class LineKind(StrEnum):
    GOODS = "goods"  # a product, checked against the catalog
    CHARGE = "charge"  # shipping, freight, handling, a fee: money, not a product
    DISCOUNT = "discount"  # an invoice-level discount or credit line with a negative amount


class LineItem(BaseModel):
    description: str
    sku: str
    quantity: Decimal = Field(description="Units, after converting packs ('2 boxes of 10' is 20)")
    unit_price: Decimal | None = Field(default=None, description="Per unit, before any line discount")
    amount: Decimal | None = None
    note: str | None = None
    kind: LineKind = LineKind.GOODS
    discount: Decimal | None = Field(default=None, description="Money taken off this line, as a positive amount")
    tax: Decimal | None = Field(default=None, description="Tax printed on this line, when tax is charged per line")
    pack: int | None = Field(
        default=None, description="Units per pack as printed ('box of 10'); quantity and unit_price are per unit"
    )


class Invoice(BaseModel):
    """What ingestion believes the document says. Values are as printed, normalized but not judged."""

    invoice_number: str | None = None
    revision: str | None = None
    vendor_name: str | None = None
    vendor_address: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = None
    payment_terms: str | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: Decimal | None = None
    tax_rate: Decimal | None = None
    tax: Decimal | None = None
    shipping: Decimal | None = Field(
        default=None, description="Shipping, freight and fees printed outside the line items, summed"
    )
    discount: Decimal | None = Field(
        default=None, description="An invoice-level discount printed below the lines, as a positive amount"
    )
    total: Decimal | None = None
    notes: str | None = None
    document_type: str = Field(default="invoice", description="invoice or credit_memo")
    amount_in_words: str | None = Field(default=None, description="The total as written out in words, as printed")
    payee: str | None = Field(
        default=None, description="Who the invoice asks us to pay, when it names someone ('payable to ...')"
    )
    part: int | None = Field(default=None, description="Position in a file that holds several invoices, from 1")
    unparsed: dict[str, str] = Field(
        default_factory=dict, description="Fields present on the document whose value could not be parsed"
    )
    corrections: list[Correction] = Field(default_factory=list)
    interpretations: list[str] = Field(
        default_factory=list, description="How ambiguous printed values were read, for the reviewer"
    )
    confidence: dict[str, float] = Field(default_factory=dict)


class Flag(BaseModel):
    code: FlagCode
    message: str = Field(description="What is wrong, in plain English")
    action: str | None = Field(default=None, description="What a reviewer does about it")
    field: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)

    @property
    def severity(self) -> Severity:
        return SEVERITY[self.code]


class Decision(BaseModel):
    """Output of one approval actor (rule, approver agent, or critic)."""

    actor: str
    verdict: Verdict
    rationale: str
    changed_from: Verdict | None = None


def tier_for(amount: Decimal | None) -> Tier | None:
    """Who signs off, by amount alone; nobody when there is no readable total. Anything a check flags is held for a
    person whatever the tier."""
    if amount is None:
        return None
    if amount > VP_MAX:
        return Tier.CFO
    return Tier.AUTO if amount < AUTO_APPROVE_BELOW else Tier.VP


def critique_rounds(tier: Tier) -> int:
    return {Tier.AUTO: 0, Tier.VP: 1, Tier.CFO: 2}[tier]


def read_field_by_field(file: str, kind: str | None) -> bool:
    """A CSV, JSON or XML file that was read as one (not, say, a PDF saved under that name)."""
    return kind in FIELD_BY_FIELD and PurePath(file.split("#")[0]).suffix.lower() == f".{kind}"


def vendor_math(flags: list[Flag], field_by_field: bool) -> list[Flag]:
    """The math errors that only a corrected invoice from the vendor can fix: figures read field by field from a CSV,
    JSON or XML file that contradict each other, with nothing else that doubts them or explains the gap."""
    if not field_by_field or any(f.code in MATH_IN_DOUBT for f in flags):
        return []
    return [f for f in flags if f.code in VENDOR_MATH]


def deciding(flags: list[Flag], field_by_field: bool, outcome: Outcome) -> list[Flag]:
    """The checks that put an invoice where it ended: what rejected it, or what holds it for a person."""
    if outcome is Outcome.REJECTED:
        return [f for f in flags if f.severity is S.BLOCK] or vendor_math(flags, field_by_field)
    return [f for f in flags if f.severity in (S.REVIEW, S.BLOCK)]


def gate(flags: list[Flag], field_by_field: bool) -> Outcome | None:
    """Held means someone at Acme can make the invoice payable; rejected means only the vendor can.
    Any BLOCK or vendor math error rejects, else any REVIEW holds for a person, else approval decides.
    A BLOCK found on an uncertain extraction is held instead, since the check may rest on misread data."""
    severities = {f.severity for f in flags}
    if S.BLOCK in severities and any(f.code in UNCERTAIN_EXTRACTION for f in flags):
        return Outcome.HELD
    if S.BLOCK in severities or vendor_math(flags, field_by_field):
        return Outcome.REJECTED
    if S.REVIEW in severities:
        return Outcome.HELD
    return None


def money(amount: Decimal | str | None, currency: str | None = None) -> str:
    if amount in (None, ""):
        return "an unknown amount"
    a = Decimal(str(amount))
    sign = "-" if a < 0 else ""
    return f"{sign}${abs(a):,.2f}" if currency in (None, HOME_CURRENCY) else f"{sign}{abs(a):,.2f} {currency}"
