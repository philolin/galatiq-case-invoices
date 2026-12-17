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
    INFO = "info"
    ESCALATE = "escalate"
    REVIEW = "review"
    BLOCK = "block"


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
    MISSING_LINE_ITEMS = "MISSING_LINE_ITEMS"
    UNSUPPORTED_CHARGES = "UNSUPPORTED_CHARGES"


S = Severity
SEVERITY: dict[FlagCode, Severity] = {
    FlagCode.UNREADABLE_DOCUMENT: S.REVIEW,
    FlagCode.MISSING_VENDOR: S.REVIEW,
    FlagCode.MISSING_INVOICE_NUMBER: S.REVIEW,
    FlagCode.MISSING_TOTAL: S.REVIEW,
    FlagCode.MISSING_DUE_DATE: S.REVIEW,
    FlagCode.MISSING_PAYMENT_TERMS: S.INFO,
    FlagCode.UNPARSEABLE_DATE: S.REVIEW,
    FlagCode.OCR_CORRECTION: S.REVIEW,
    FlagCode.LOW_CONFIDENCE: S.REVIEW,
    FlagCode.UNKNOWN_VENDOR: S.REVIEW,
    FlagCode.VENDOR_NAME_MISMATCH: S.REVIEW,
    FlagCode.UNKNOWN_ITEM: S.BLOCK,
    FlagCode.OUT_OF_STOCK: S.BLOCK,
    FlagCode.QTY_EXCEEDS_STOCK: S.BLOCK,
    FlagCode.NONPOSITIVE_QUANTITY: S.REVIEW,
    FlagCode.LINE_MATH_MISMATCH: S.REVIEW,
    FlagCode.SUBTOTAL_MISMATCH: S.REVIEW,
    FlagCode.TAX_MISMATCH: S.REVIEW,
    FlagCode.TOTAL_MISMATCH: S.REVIEW,
    FlagCode.NEGATIVE_TOTAL: S.REVIEW,
    FlagCode.PRICE_VARIANCE: S.ESCALATE,
    FlagCode.NON_USD_CURRENCY: S.ESCALATE,
    FlagCode.DUE_BEFORE_TERMS: S.ESCALATE,
    FlagCode.FRAUD_SIGNALS: S.REVIEW,
    FlagCode.DUPLICATE_INVOICE: S.REVIEW,
    FlagCode.MISSING_LINE_ITEMS: S.REVIEW,
    FlagCode.UNSUPPORTED_CHARGES: S.REVIEW,
}
# When the extraction itself is in doubt, a blocking check may be wrong too, so a human decides.
UNCERTAIN_EXTRACTION = {FlagCode.UNREADABLE_DOCUMENT, FlagCode.MISSING_INVOICE_NUMBER, FlagCode.MISSING_TOTAL,
                        FlagCode.MISSING_LINE_ITEMS, FlagCode.LOW_CONFIDENCE, FlagCode.OCR_CORRECTION}
MAX_SHIPPING_SHARE = Decimal("0.10")
MAX_TAX_RATE = Decimal("0.15")
# Product rule: a new or unknown vendor always escalates, in addition to needing onboarding review.
ESCALATES_TIER = {code for code, sev in SEVERITY.items() if sev is S.ESCALATE} | {
    FlagCode.UNKNOWN_VENDOR, FlagCode.MISSING_VENDOR}


class Tier(StrEnum):
    AUTO = "auto"
    VP = "vp"
    CFO = "cfo"


class Outcome(StrEnum):
    PAID = "paid"
    REJECTED = "rejected"
    HUMAN_REVIEW = "human_review"


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    NEEDS_HUMAN = "needs_human"


VERDICT_OUTCOME = {Verdict.APPROVE: Outcome.PAID, Verdict.REJECT: Outcome.REJECTED, Verdict.NEEDS_HUMAN: Outcome.HUMAN_REVIEW}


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
    message: str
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


def tier_for(amount: Decimal | None, flags: list[Flag]) -> Tier:
    base = Tier.AUTO if amount is not None and amount < AUTO_APPROVE_BELOW else Tier.VP
    if amount is not None and amount > VP_MAX:
        base = Tier.CFO
    if base is Tier.AUTO and any(f.code in ESCALATES_TIER for f in flags):
        return Tier.VP
    return base


def critique_rounds(tier: Tier) -> int:
    return {Tier.AUTO: 0, Tier.VP: 1, Tier.CFO: 2}[tier]


def gate(flags: list[Flag]) -> Outcome | None:
    """Deterministic precedence: any BLOCK rejects, else any REVIEW holds for a human, else approval decides.
    A BLOCK found on an uncertain extraction is held for a human instead, since the check may rest on misread data."""
    severities = {f.severity for f in flags}
    if S.BLOCK in severities and any(f.code in UNCERTAIN_EXTRACTION for f in flags):
        return Outcome.HUMAN_REVIEW
    if S.BLOCK in severities:
        return Outcome.REJECTED
    if S.REVIEW in severities:
        return Outcome.HUMAN_REVIEW
    return None
