"""Core types and the AP policy tables.

Everything that decides money lives here or in validation.py and is plain code:
flag severities, approval tiers, and the precedence that turns flags into an outcome.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

CENT = Decimal("0.01")
AUTO_APPROVE_BELOW = Decimal("5000")
VP_MAX = Decimal("25000")
PRICE_VARIANCE_TOLERANCE = Decimal("0.10")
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


S = Severity
SEVERITY: dict[FlagCode, Severity] = {
    FlagCode.UNREADABLE_DOCUMENT: S.REVIEW,
    FlagCode.MISSING_VENDOR: S.REVIEW,
    FlagCode.MISSING_INVOICE_NUMBER: S.REVIEW,
    FlagCode.MISSING_TOTAL: S.REVIEW,
    FlagCode.MISSING_DUE_DATE: S.REVIEW,
    FlagCode.MISSING_PAYMENT_TERMS: S.INFO,
    FlagCode.UNPARSEABLE_DATE: S.REVIEW,
    FlagCode.OCR_CORRECTION: S.REVIEW,  # a letter printed where a digit belongs: a person compares the repaired value with the original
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
    FlagCode.POSSIBLE_DUPLICATE: S.REVIEW,  # same goods and total under a new number: a repeat order or a renumbered copy
    FlagCode.MISSING_LINE_ITEMS: S.REVIEW,
    FlagCode.UNSUPPORTED_CHARGES: S.REVIEW,
    FlagCode.SUPERSEDED_BY_REVISION: S.REVIEW,  # a revised version of this invoice is in the same batch: pay neither until one is confirmed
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
}
# When the extraction itself is in doubt, a blocking check may be wrong too, so a human decides.
UNCERTAIN_EXTRACTION = {FlagCode.UNREADABLE_DOCUMENT, FlagCode.MISSING_INVOICE_NUMBER, FlagCode.MISSING_TOTAL,
                        FlagCode.MISSING_LINE_ITEMS, FlagCode.LOW_CONFIDENCE}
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


class LineItem(BaseModel):
    description: str
    sku: str
    quantity: Decimal
    unit_price: Decimal | None = None
    amount: Decimal | None = None
    note: str | None = None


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
    shipping: Decimal | None = None
    total: Decimal | None = None
    notes: str | None = None
    unparsed: dict[str, str] = Field(default_factory=dict, description="Fields present on the document whose value could not be parsed")
    corrections: list[Correction] = Field(default_factory=list)
    confidence: dict[str, float] = Field(default_factory=dict)


class Flag(BaseModel):
    code: FlagCode
    message: str = Field(description="What is wrong, in plain English")
    action: str | None = Field(None, description="What a reviewer does about it")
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


def tier_for(amount: Decimal | None) -> Tier:
    """Who signs off, by amount alone. Anything a check flags is held for a person whatever the tier."""
    if amount is not None and amount > VP_MAX:
        return Tier.CFO
    return Tier.AUTO if amount is not None and amount < AUTO_APPROVE_BELOW else Tier.VP


def critique_rounds(tier: Tier) -> int:
    return {Tier.AUTO: 0, Tier.VP: 1, Tier.CFO: 2}[tier]


def gate(flags: list[Flag]) -> Outcome | None:
    """Any BLOCK rejects, else any REVIEW holds for a person, else approval decides.
    A BLOCK found on an uncertain extraction is held instead, since the check may rest on misread data."""
    severities = {f.severity for f in flags}
    if S.BLOCK in severities and any(f.code in UNCERTAIN_EXTRACTION for f in flags):
        return Outcome.HELD
    if S.BLOCK in severities:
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
