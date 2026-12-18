"""Paying twice must be impossible, through the pipeline and directly at the payment layer."""

from decimal import Decimal

from conftest import INVOICES

from invoice_agents.domain import FlagCode, Outcome
from invoice_agents.payment import idempotency_key, pay


def bank_transfers(ledger) -> int:
    return ledger.conn.execute("SELECT COUNT(*) FROM bank_transfers").fetchone()[0]


def test_same_file_twice_returns_the_first_decision_and_pays_once(pipeline, ledger):
    first = pipeline.run(INVOICES / "invoice_1004.json")
    second = pipeline.run(INVOICES / "invoice_1004.json")
    assert first.outcome is Outcome.PAID and not first.decided_earlier
    assert second.decided_earlier and second.trace_id == first.trace_id and second.payment == first.payment
    assert bank_transfers(ledger) == 1
    assert len(ledger.runs()) == 1


def test_a_copy_under_another_name_is_rejected_as_a_duplicate(pipeline, ledger, tmp_path):
    copy = tmp_path / "copy_of_1004.json"
    copy.write_bytes((INVOICES / "invoice_1004.json").read_bytes())
    pipeline.run(INVOICES / "invoice_1004.json")
    second = pipeline.run(copy)
    assert second.outcome is Outcome.REJECTED and FlagCode.DUPLICATE_INVOICE in {f.code for f in second.flags}
    assert bank_transfers(ledger) == 1


def test_revised_invoice_after_payment_is_held(pipeline, ledger):
    pipeline.run(INVOICES / "invoice_1004.json")
    revised = pipeline.run(INVOICES / "invoice_1004_revised.json")
    assert revised.outcome is Outcome.HELD
    rev = next(f for f in revised.flags if f.code is FlagCode.REVISED_INVOICE)
    assert rev.evidence["prior_paid"] is True
    assert "pay only the $4,050.00 difference" in rev.action
    assert bank_transfers(ledger) == 1


def test_payment_layer_refuses_second_payment_without_duplicate_detection(ledger):
    """Call pay() directly, as a buggy caller would, bypassing validation entirely."""
    a = pay(ledger, "trace-a", "a.json", "sha-a", "V003", "Precision Parts Ltd.", "INV-1004", Decimal("1890.00"), "USD")
    b = pay(ledger, "trace-b", "b.json", "sha-b", "V003", "Precision Parts Ltd.", "INV-1004", Decimal("5940.00"), "USD")
    assert (a.status, b.status) == ("sent", "already_paid")
    assert b.transfer_id == a.transfer_id and b.first_trace_id == "trace-a"
    assert bank_transfers(ledger) == 1


def test_crash_between_reserve_and_bank_call_resumes_without_double_pay(ledger):
    key = idempotency_key("V003", "INV-1004")
    ledger.conn.execute(
        "INSERT INTO payments (idempotency_key, trace_id, vendor_id, invoice_number, amount, currency, status, "
        "created_at, file, sha256) "
        "VALUES (?, 'crashed', 'V003', 'INV-1004', '1890.00', 'USD', 'pending', 'x', 'a.json', 'sha-a')",
        (key,),
    )
    resumed = pay(
        ledger, "retry", "a.json", "sha-a", "V003", "Precision Parts Ltd.", "INV-1004", Decimal("1890.00"), "USD"
    )
    again = pay(
        ledger, "retry2", "b.json", "sha-b", "V003", "Precision Parts Ltd.", "INV-1004", Decimal("1890.00"), "USD"
    )
    assert resumed.status == "sent" and again.status == "already_paid"
    assert bank_transfers(ledger) == 1


def test_bank_dedupes_on_key_even_if_ledger_row_is_lost(ledger):
    from invoice_agents.payment import mock_payment

    r1 = mock_payment(ledger, "Precision Parts Ltd.", Decimal("1890.00"), "USD", "k1")
    r2 = mock_payment(ledger, "Precision Parts Ltd.", Decimal("1890.00"), "USD", "k1")
    assert r1["transfer_id"] == r2["transfer_id"] and r2["replayed"] is True
    assert bank_transfers(ledger) == 1


def test_a_file_that_cannot_be_read_is_held_and_the_batch_goes_on(pipeline, ledger, tmp_path):
    gone = tmp_path / "gone.json"
    gone.symlink_to(tmp_path / "missing.json")
    first = pipeline.run(gone)
    second = pipeline.run(INVOICES / "invoice_1004.json")
    assert first.outcome is Outcome.HELD and first.payment is None
    assert second.outcome is Outcome.PAID and bank_transfers(ledger) == 1
