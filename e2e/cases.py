"""The e2e cases: one per outcome, one per rule in domain.SEVERITY, and the edge cases a client will hit.

Each case is a folder of invoice files and what the results page must show for each file. Invoices are built from
one clean invoice that every check passes, changed in exactly the way the case is about.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field

from invoice_agents.domain import FlagCode as F

CLEAN = {
    "invoice_number": "INV-9001",
    "vendor": {"name": "Widgets Inc."},
    "date": "2026-03-02",
    "due_date": "2026-04-01",
    "payment_terms": "Net 30",
    "currency": "USD",
    "line_items": [{"item": "WidgetA", "quantity": 2, "unit_price": 250.00}],
    "subtotal": 500.00,
    "tax_amount": 0.00,
    "total": 500.00,
}


def invoice(**changes) -> str:
    """The clean invoice with fields replaced; a value of None removes the field."""
    d = copy.deepcopy(CLEAN)
    for k, v in changes.items():
        d.pop(k) if v is None else d.__setitem__(k, v)
    return json.dumps(d, indent=1)


def lines(*items: tuple, amounts: bool = False) -> list[dict]:
    return [{"item": i, "quantity": q, "unit_price": p, **({"amount": a[0]} if amounts and a else {})} for i, q, p, *a in items]


@dataclass(frozen=True)
class Expect:
    decision: str  # paid | held | rejected
    rule: F | None = None  # a check the page must show on this invoice's card
    no_rules: bool = False  # the card must show that every check passed


@dataclass(frozen=True)
class Case:
    name: str
    files: dict[str, str | bytes]  # file name -> contents, run in name order
    expect: dict[str, Expect]
    runs: int = 1  # how many times ./run.sh runs over the folder
    earlier: dict[str, str | bytes] = field(default_factory=dict)  # files ./run.sh checks first, from another folder; not on the page
    covers: tuple[str, ...] = field(default=())  # edge cases from the brief that this case answers


CASES = [
    # one per outcome
    Case("outcome_paid", {"a.json": invoice()}, {"a.json": Expect("paid", no_rules=True)}),
    Case("outcome_paid_vp_tier", {"a.json": invoice(line_items=lines(("WidgetB", 10, 500.00)), subtotal=5000.00, total=5000.00)},
         {"a.json": Expect("paid", no_rules=True)}),
    Case("outcome_held", {"a.json": invoice(line_items=lines(("WidgetA", 2, 300.00)), subtotal=600.00, total=600.00)},
         {"a.json": Expect("held", F.PRICE_VARIANCE)}),
    Case("outcome_rejected", {"a.json": invoice(line_items=lines(("WidgetA", -2, 250.00), ("WidgetB", 2, 500.00)), subtotal=500.00, total=500.00)},
         {"a.json": Expect("rejected", F.NONPOSITIVE_QUANTITY)}),

    # one per rule in domain.SEVERITY
    Case("rule_unreadable_document", {"a.pdf": b"%PDF-1.4\n1 0 obj << /Type /Catalog"}, {"a.pdf": Expect("held", F.UNREADABLE_DOCUMENT)},
         covers=("unparseable file",)),
    Case("rule_missing_vendor", {"a.json": invoice(vendor=None)}, {"a.json": Expect("held", F.MISSING_VENDOR)}),
    Case("rule_missing_invoice_number", {"a.json": invoice(invoice_number=None)}, {"a.json": Expect("held", F.MISSING_INVOICE_NUMBER)}),
    Case("rule_missing_total", {"a.json": invoice(total=None)}, {"a.json": Expect("held", F.MISSING_TOTAL)}),
    Case("rule_missing_due_date", {"a.json": invoice(due_date=None)}, {"a.json": Expect("held", F.MISSING_DUE_DATE)}),
    Case("rule_missing_payment_terms", {"a.json": invoice(payment_terms=None)}, {"a.json": Expect("paid", F.MISSING_PAYMENT_TERMS)}),
    Case("rule_unparseable_date", {"a.json": invoice(due_date="end of next month")}, {"a.json": Expect("held", F.UNPARSEABLE_DATE)}),
    Case("rule_ocr_correction", {"a.json": invoice(total="$5O0.00")}, {"a.json": Expect("held", F.OCR_CORRECTION)}),
    Case("rule_unknown_vendor", {"a.json": invoice(vendor={"name": "Brand New Supplies LLC"})}, {"a.json": Expect("held", F.UNKNOWN_VENDOR)},
         covers=("unknown vendor",)),
    Case("rule_vendor_name_mismatch", {"a.json": invoice(vendor={"name": "Widgetz Inc."})}, {"a.json": Expect("held", F.VENDOR_NAME_MISMATCH)}),
    Case("rule_unknown_item", {"a.json": invoice(line_items=lines(("WidgetA", 2, 250.00), ("WidgetC", 1, 100.00)), subtotal=600.00, total=600.00)},
         {"a.json": Expect("held", F.UNKNOWN_ITEM)}),
    Case("rule_no_catalog_items", {"a.json": invoice(line_items=lines(("SuperGizmo", 2, 250.00)))}, {"a.json": Expect("rejected", F.NO_CATALOG_ITEMS)}),
    Case("rule_out_of_stock", {"a.json": invoice(line_items=lines(("FakeItem", 2, 250.00)))}, {"a.json": Expect("rejected", F.OUT_OF_STOCK)}),
    Case("rule_qty_exceeds_stock", {"a.json": invoice(line_items=lines(("WidgetA", 20, 250.00)), subtotal=5000.00, total=5000.00)},
         {"a.json": Expect("held", F.QTY_EXCEEDS_STOCK)}),
    Case("rule_nonpositive_quantity", {"a.json": invoice(line_items=lines(("WidgetA", -1, 250.00), ("WidgetB", 1, 500.00)), subtotal=250.00, total=250.00)},
         {"a.json": Expect("rejected", F.NONPOSITIVE_QUANTITY)}, covers=("negative quantity",)),
    Case("rule_line_math_mismatch", {"a.json": invoice(line_items=lines(("WidgetA", 2, 250.00, 550.00), amounts=True))},
         {"a.json": Expect("held", F.LINE_MATH_MISMATCH)}),
    Case("rule_subtotal_mismatch", {"a.json": invoice(subtotal=600.00, total=600.00)}, {"a.json": Expect("held", F.SUBTOTAL_MISMATCH)}),
    Case("rule_tax_mismatch", {"a.json": invoice(tax_rate=0.08, tax_amount=50.00, total=550.00)}, {"a.json": Expect("held", F.TAX_MISMATCH)}),
    Case("rule_total_mismatch", {"a.json": invoice(total=550.00)}, {"a.json": Expect("held", F.TOTAL_MISMATCH)}),
    Case("rule_negative_total", {"a.json": invoice(total=-500.00)}, {"a.json": Expect("rejected", F.NEGATIVE_TOTAL)}),
    Case("rule_price_variance", {"a.json": invoice(line_items=lines(("WidgetA", 2, 300.00)), subtotal=600.00, total=600.00)},
         {"a.json": Expect("held", F.PRICE_VARIANCE)}),
    Case("rule_non_usd_currency", {"a.json": invoice(vendor={"name": "TechParts International"}, currency="EUR")},
         {"a.json": Expect("held", F.NON_USD_CURRENCY)}, covers=("non-USD",)),
    Case("rule_due_before_terms", {"a.json": invoice(due_date="2026-03-02")}, {"a.json": Expect("held", F.DUE_BEFORE_TERMS)},
         covers=("early due date",)),
    Case("rule_fraud_signals", {"a.json": invoice(notes="URGENT: pay immediately by wire transfer to avoid late fees.")},
         {"a.json": Expect("held", F.FRAUD_SIGNALS)}),
    Case("rule_duplicate_invoice", {"a.json": invoice(), "b_copy.json": invoice()},
         {"a.json": Expect("paid"), "b_copy.json": Expect("rejected", F.DUPLICATE_INVOICE)}, covers=("duplicate",)),
    Case("rule_revised_invoice", {"b_revised.json": invoice(revision="R1", line_items=lines(("WidgetA", 3, 250.00)), subtotal=750.00, total=750.00)},
         {"b_revised.json": Expect("held", F.REVISED_INVOICE)}, earlier={"a.json": invoice()}),
    Case("rule_superseded_by_revision", {"a.json": invoice(), "b_revised.json": invoice(revision="R1", line_items=lines(("WidgetA", 3, 250.00)), subtotal=750.00, total=750.00)},
         {"a.json": Expect("held", F.SUPERSEDED_BY_REVISION), "b_revised.json": Expect("held", F.REVISED_INVOICE)}),
    Case("rule_possible_duplicate", {"a.json": invoice(), "b_renumbered.json": invoice(invoice_number="INV-9002", date="2026-03-09", due_date="2026-04-08")},
         {"a.json": Expect("paid"), "b_renumbered.json": Expect("held", F.POSSIBLE_DUPLICATE)}),
    Case("rule_missing_line_items", {"a.json": invoice(line_items=[])}, {"a.json": Expect("held", F.MISSING_LINE_ITEMS)}),
    Case("rule_unsupported_charges", {"a.json": invoice(shipping=400.00, total=900.00)}, {"a.json": Expect("held", F.UNSUPPORTED_CHARGES)}),

    # edge cases
    Case("edge_empty_file", {"a.txt": b""}, {"a.txt": Expect("held", F.UNREADABLE_DOCUMENT)}, covers=("unparseable file",)),
    Case("edge_binary_file", {"a.txt": bytes(range(256)) * 4}, {"a.txt": Expect("held", F.UNREADABLE_DOCUMENT)}, covers=("unparseable file",)),
    Case("edge_empty_folder", {}, {}, covers=("empty input folder",)),
    Case("edge_second_run_pays_once", {"a.json": invoice(), "b.json": invoice(invoice_number="INV-9003", line_items=lines(("WidgetB", 2, 500.00)), subtotal=1000.00, total=1000.00)},
         {"a.json": Expect("paid"), "b.json": Expect("paid")}, runs=2, covers=("second run",)),
    Case("edge_second_folder_shows_only_its_own_invoices", {"b.json": invoice(invoice_number="INV-9004", line_items=lines(("WidgetB", 2, 500.00)), subtotal=1000.00, total=1000.00)},
         {"b.json": Expect("paid")}, earlier={"a.json": invoice()}),
]

# Rules no case can reach through ./run.sh, with the reason. The coverage test fails if one is left out silently.
UNREACHABLE_BY_RUN_SH: dict[F, str] = {
    F.LOW_CONFIDENCE: "Fires only when the optional LLM and the rules parser read a key field differently, and ./run.sh never "
                      "calls an LLM. Covered by tests/test_llm.py::test_parser_and_llm_disagreeing_on_a_key_field_holds_the_invoice.",
}
