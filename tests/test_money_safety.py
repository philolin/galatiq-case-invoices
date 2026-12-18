"""Regression tests for the payment-safety bugs an independent review reproduced. Each builds the
adversarial invoice it describes and checks that no money moves."""

import json
import sqlite3
from decimal import Decimal

import pytest
from conftest import INVOICES

from invoice_agents.domain import FlagCode as F
from invoice_agents.domain import Outcome
from invoice_agents.normalize import invoice_number, money

BASE = """INVOICE
Vendor: Widgets Inc.
Invoice Number: {num}
Date: 2026-01-15
Due Date: 2026-02-20
{extra_header}
Items:
  WidgetA    qty: 2    unit price: {price}
{extra_lines}
Total Amount: {total}

Payment Terms: Net 30
{note}
"""


def invoice(tmp_path, name, num="INV-5001", price="$250.00", total="$500.00", extra_header="", extra_lines="", note=""):
    p = tmp_path / name
    p.write_text(
        BASE.format(num=num, price=price, total=total, extra_header=extra_header, extra_lines=extra_lines, note=note)
    )
    return p


def transfers(ledger) -> int:
    return ledger.conn.execute("SELECT COUNT(*) FROM bank_transfers").fetchone()[0]


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("€500,00", "500.00"),
        ("1.234,56", "1234.56"),
        ("1,234.56", "1234.56"),
        ("1,234", "1234.00"),
        ("$-500.00", "-500.00"),
        ("500.00-", "-500.00"),
        ("USD -500.00", "-500.00"),
        ("500.00 CR", "-500.00"),
        ("(75.00)", "-75.00"),
    ],
)
def test_money_reads_signs_and_decimal_commas(raw, expected):
    assert money(raw) == Decimal(expected)


def test_decimal_comma_invoice_is_not_overpaid(pipeline, tmp_path, ledger):
    p = invoice(tmp_path, "eur.txt", price="€250,00", total="€500,00", extra_header="Currency: EUR")
    r = pipeline.run(p)
    assert r.invoice.total == Decimal("500.00")
    assert r.payment is None or Decimal(r.payment["amount"]) == Decimal("500.00")


def test_credit_memo_with_inline_minus_is_not_paid(pipeline, tmp_path, ledger):
    r = pipeline.run(invoice(tmp_path, "credit.txt", price="$-250.00", total="$-500.00"))
    assert r.outcome is not Outcome.PAID and F.NEGATIVE_TOTAL in {f.code for f in r.flags}
    assert transfers(ledger) == 0


def test_resubmission_with_leading_zero_and_new_date_is_caught(pipeline, tmp_path, ledger):
    d = json.loads((INVOICES / "invoice_1004.json").read_text())
    d.update(invoice_number="INV-01004", date="2026-02-05", due_date="2026-03-07")
    (tmp_path / "dup.json").write_text(json.dumps(d))
    assert invoice_number("INV-01004") == "INV-1004"
    pipeline.run(INVOICES / "invoice_1004.json")
    r = pipeline.run(tmp_path / "dup.json")
    assert r.outcome is Outcome.REJECTED and F.DUPLICATE_INVOICE in {f.code for f in r.flags}
    assert transfers(ledger) == 1


def test_renumbered_redated_copy_matches_on_line_items(pipeline, tmp_path, ledger):
    d = json.loads((INVOICES / "invoice_1004.json").read_text())
    d.update(invoice_number="INV-7777", date="2026-02-05", due_date="2026-03-07")
    (tmp_path / "renum.json").write_text(json.dumps(d))
    pipeline.run(INVOICES / "invoice_1004.json")
    r = pipeline.run(tmp_path / "renum.json")
    dup = next(f for f in r.flags if f.code is F.POSSIBLE_DUPLICATE)
    assert "INV-1004" in dup.message and r.outcome is Outcome.HELD
    assert transfers(ledger) == 1


def test_shipping_that_dwarfs_the_goods_is_held(pipeline, tmp_path, ledger):
    r = pipeline.run(invoice(tmp_path, "ship.txt", total="$90,000.00", extra_lines="Shipping: $89,500.00"))
    assert F.UNSUPPORTED_CHARGES in {f.code for f in r.flags} and r.outcome is Outcome.HELD
    assert transfers(ledger) == 0


def test_invoice_with_no_line_items_is_held(pipeline, tmp_path, ledger):
    p = tmp_path / "nolines.txt"
    p.write_text(
        "INVOICE\nVendor: Widgets Inc.\nInvoice Number: INV-5002\nDate: 2026-01-15\nDue Date: 2026-02-20\n"
        "For services rendered in January.\nTotal Amount: $4,900.00\nPayment Terms: Net 30\n"
    )
    r = pipeline.run(p)
    assert F.MISSING_LINE_ITEMS in {f.code for f in r.flags} and r.outcome is Outcome.HELD


def test_changed_bank_details_alone_is_a_fraud_signal(pipeline, tmp_path, ledger):
    r = pipeline.run(
        invoice(
            tmp_path, "bec.txt", note="Note: Please remit to our new bank details: Acct 99887766, routing 021000021."
        )
    )
    assert F.FRAUD_SIGNALS in {f.code for f in r.flags} and transfers(ledger) == 0


def test_resuming_a_pending_payment_with_a_different_amount_is_refused(ledger):
    from invoice_agents.payment import PaymentRefused, idempotency_key, pay

    k = idempotency_key("V001", "INV-9")
    ledger.conn.execute(
        "INSERT INTO payments (idempotency_key, trace_id, vendor_id, invoice_number, amount, currency, status, "
        "created_at, file, sha256) "
        "VALUES (?, 'traceA', 'V001', 'INV-9', '100.00', 'USD', 'pending', 'x', 'a.json', 'sha-a')",
        (k,),
    )
    with pytest.raises(PaymentRefused):
        pay(ledger, "traceB", "a.json", "sha-a", "V001", "Widgets Inc.", "INV-9", Decimal("5000.00"), "USD")
    assert transfers(ledger) == 0


def test_error_after_payment_does_not_claim_nothing_was_paid(pipeline, ledger):
    original = ledger.audit

    def fail_on_pay(trace_id, stage, *rest):
        if stage == "pay":
            raise sqlite3.OperationalError("database is locked")
        return original(trace_id, stage, *rest)

    ledger.audit = fail_on_pay
    r = pipeline.run(INVOICES / "invoice_1004.json")
    assert r.outcome is Outcome.HELD and transfers(ledger) == 1
    assert "Nothing was paid" not in r.reason and "already made" in r.reason


def test_audit_trail_is_append_only_and_replay_reads_stage_events(pipeline, ledger):
    from invoice_agents.render import derive_outcome

    r = pipeline.run(INVOICES / "invoice_1004.json")
    with pytest.raises(sqlite3.IntegrityError):
        ledger.conn.execute("DELETE FROM audit_events WHERE trace_id = ?", (r.trace_id,))
    with pytest.raises(sqlite3.IntegrityError):
        ledger.conn.execute("UPDATE audit_events SET verdict = 'x' WHERE trace_id = ?", (r.trace_id,))
    events = ledger.audit_trail(r.trace_id)
    assert derive_outcome(events, r.file)[0] is Outcome.PAID
    without_pay = [e for e in events if e["stage"] != "pay"]
    assert derive_outcome(without_pay, r.file)[0] is Outcome.HELD


def test_unreadable_layout_is_reviewed_not_rejected(pipeline, tmp_path):
    p = tmp_path / "camel.json"
    p.write_text(
        json.dumps(
            {
                "invoiceNumber": "INV-1",
                "vendorName": "Widgets Inc.",
                "items": [{"productCode": "WidgetA", "quantity": 2, "unitPrice": 250.0}],
                "grandTotal": 500.0,
            }
        )
    )
    r = pipeline.run(p)
    assert r.outcome is Outcome.HELD


def test_copy_of_a_half_read_invoice_is_held_not_paid(pipeline, tmp_path, ledger):
    """The first copy arrives in a layout whose header cannot be read, so it is held without a vendor.
    A readable copy with the same items and total must not be paid while the first waits for a person."""
    half = tmp_path / "a_half.txt"
    half.write_text("Items:\n  WidgetA    qty: 2    unit price: $250.00\nTotal Amount: $500.00\n")
    first = pipeline.run(half)
    assert first.outcome is Outcome.HELD and not first.invoice.vendor_name
    r = pipeline.run(invoice(tmp_path, "b_full.txt"))
    assert r.outcome is Outcome.HELD and F.POSSIBLE_DUPLICATE in {f.code for f in r.flags}
    assert transfers(ledger) == 0


@pytest.mark.parametrize(
    "order",
    [
        ["invoice_1012.txt"],
        ["invoice_1012.pdf"],
        ["invoice_1012.txt", "invoice_1012.pdf"],
        ["invoice_1012.pdf", "invoice_1012.txt"],
    ],
)
def test_lookalike_vendor_declaring_its_own_former_name_is_never_paid(pipeline, ledger, order):
    results = [pipeline.run(INVOICES / f) for f in order]
    assert results[0].outcome is Outcome.HELD
    assert F.VENDOR_NAME_MISMATCH in {f.code for f in results[0].flags}
    assert all(r.outcome is Outcome.REJECTED for r in results[1:])
    assert transfers(ledger) == 0


def test_zero_stock_alone_holds_a_product_we_buy(inventory, ledger):
    from invoice_agents.orchestrator import Pipeline
    from invoice_agents.store import Reference

    with sqlite3.connect(inventory) as conn:
        conn.execute("UPDATE inventory SET stock = 0 WHERE item = 'WidgetA'")
    r = Pipeline(Reference(inventory), ledger).run(INVOICES / "invoice_1006.csv")
    assert r.outcome is Outcome.HELD
    assert {f.code for f in r.flags} >= {F.QTY_EXCEEDS_STOCK} and F.OUT_OF_STOCK not in {f.code for f in r.flags}
    assert transfers(ledger) == 0


@pytest.mark.parametrize("file", ["invoice_1002.txt", "invoice_1005.json"])
def test_stock_shortfall_is_held_and_never_paid_even_on_rerun(pipeline, ledger, file):
    first, rerun = pipeline.run(INVOICES / file), pipeline.run(INVOICES / file)
    assert first.outcome is Outcome.HELD and rerun.outcome is not Outcome.PAID
    assert [d.actor for d in first.decisions] == ["policy:gate"]  # the approver and critic are never consulted
    assert transfers(ledger) == 0
