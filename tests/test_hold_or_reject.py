"""Held means someone at Acme can make the invoice payable; rejected means only a corrected invoice from the vendor
can. Figures that contradict each other on a CSV, JSON or XML file are the vendor's to correct, so they reject."""

import json

import pytest

from invoice_agents.domain import FlagCode, Outcome, Team
from invoice_agents.render import derive_outcome, short_reason

MATH = {FlagCode.TOTAL_MISMATCH, FlagCode.SUBTOTAL_MISMATCH, FlagCode.TAX_MISMATCH, FlagCode.LINE_MATH_MISMATCH}


def json_invoice(number: str, total: str, shipping: str | None = None, returned: int = 0) -> str:
    """Widgets Inc. bills 4 WidgetA at the catalog price: $1,000, no tax, so the right total is $1,000. A returned
    quantity adds a negative line, which no corrected total can make payable."""
    lines = [{"item": "WidgetA", "quantity": 4, "unit_price": 250.00, "amount": 1000.00}]
    if returned:
        lines.append({"item": "WidgetA", "quantity": -returned, "unit_price": 250.00, "amount": -250.00 * returned})
    body = {
        "invoice_number": number,
        "vendor": {"name": "Widgets Inc."},
        "date": "2026-01-27",
        "due_date": "2026-02-26",
        "line_items": lines,
        "subtotal": 1000.00 - 250.00 * returned,
        "tax_amount": 0.00,
        "total": float(total),
        "currency": "USD",
        "payment_terms": "Net 30",
    }
    if shipping is not None:
        body["shipping"] = float(shipping)
    return json.dumps(body, indent=2)


FORMATS = {
    "json": json_invoice("INV-7001", "1100.00"),
    "csv": "field,value\ninvoice_number,INV-7001\nvendor,Widgets Inc.\ndate,2026-01-27\ndue_date,2026-02-26\n"
    "item,WidgetA\nquantity,4\nunit_price,250.00\nsubtotal,1000.00\ntax,0.00\ntotal,1100.00\npayment_terms,Net 30\n",
    "xml": "<invoice><header><invoice_number>INV-7001</invoice_number><vendor>Widgets Inc.</vendor>"
    "<date>2026-01-27</date><due_date>2026-02-26</due_date><currency>USD</currency></header><line_items><item>"
    "<name>WidgetA</name><quantity>4</quantity><unit_price>250.00</unit_price></item></line_items><totals>"
    "<subtotal>1000.00</subtotal><tax_amount>0.00</tax_amount><total>1100.00</total></totals>"
    "<payment_terms>Net 30</payment_terms></invoice>",
    "txt": "INVOICE\n\nVendor: Widgets Inc.\nInvoice Number: INV-7001\nDate: 2026-01-27\nDue Date: 2026-02-26\n\n"
    "Items:\n  WidgetA    qty: 4    unit price: $250.00\n\nSubtotal: $1,000.00\nTax (0%): $0.00\n"
    "Total Amount: $1,100.00\n\nPayment Terms: Net 30\n",
}


def test_a_total_that_contradicts_the_invoice_is_sent_back_to_the_vendor(pipeline, ledger, tmp_path):
    path = tmp_path / "invoice_7001.json"
    path.write_text(FORMATS["json"])
    r = pipeline.run(path)

    assert r.outcome is Outcome.REJECTED
    assert {f.code for f in r.flags} == {FlagCode.TOTAL_MISMATCH}
    assert r.reasons == [next(f.message for f in r.flags) + "."]
    assert short_reason(r) == "total doesn't add up"
    assert [(s.who, s.what) for s in r.next_steps] == [
        (Team.AP, "Ask the vendor for a corrected invoice; do not pay a total that does not add up.")
    ]
    assert derive_outcome(ledger.audit_trail(r.trace_id), r.file)[0] is Outcome.REJECTED
    assert ledger.conn.execute("SELECT COUNT(*) FROM bank_transfers").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("kind", "body", "outcome"),
    [
        ("json", FORMATS["json"], Outcome.REJECTED),
        ("csv", FORMATS["csv"], Outcome.REJECTED),
        ("xml", FORMATS["xml"], Outcome.REJECTED),
        # Read from free text, so the gap may be our reading: a person compares it with the document.
        ("txt", FORMATS["txt"], Outcome.HELD),
        # Shipping far above the goods casts doubt on the figures, so a person looks before the vendor is asked.
        ("json", json_invoice("INV-7001", "1700.00", shipping="600.00"), Outcome.HELD),
    ],
    ids=["json", "csv", "xml", "text-held", "doubt-held"],
)
def test_only_math_read_field_by_field_with_nothing_else_in_doubt_rejects(pipeline, tmp_path, kind, body, outcome):
    path = tmp_path / f"invoice_7001.{kind}"
    path.write_text(body)
    r = pipeline.run(path)

    assert {f.code for f in r.flags} & MATH
    assert r.outcome is outcome


@pytest.mark.parametrize(
    "rejected",
    [json_invoice("INV-7001", "1100.00"), json_invoice("INV-7001", "750.00", returned=1)],
    ids=["total-wrong", "negative-line"],
)
def test_a_corrected_invoice_after_a_rejection_is_paid_once(pipeline, ledger, tmp_path, rejected):
    wrong, corrected, resend = (tmp_path / f"invoice_7001{s}.json" for s in ("", "_corrected", "_corrected_copy"))
    wrong.write_text(rejected)
    corrected.write_text(json_invoice("INV-7001", "1000.00"))
    resend.write_bytes(corrected.read_bytes())
    transfers = "SELECT COUNT(*), GROUP_CONCAT(amount) FROM bank_transfers"

    first = [pipeline.run_batch([p])[0] for p in (wrong, corrected, resend)]

    assert [r.outcome for r in first] == [Outcome.REJECTED, Outcome.PAID, Outcome.REJECTED]
    assert {f.code for f in first[1].flags} <= {FlagCode.MISSING_PAYMENT_TERMS}
    assert FlagCode.DUPLICATE_INVOICE in {f.code for f in first[2].flags}
    assert tuple(ledger.conn.execute(transfers).fetchone()) == (1, "1000.00")

    again = pipeline.run_batch([wrong, corrected, resend])

    assert [r.outcome for r in again] == [r.outcome for r in first]
    assert all(r.decided_earlier for r in again)
    assert tuple(ledger.conn.execute(transfers).fetchone()) == (1, "1000.00")
