"""General rules behind the third blind attack (eval/attack3), each on made-up text: a renumbered copy of a paid
invoice however long after, an invoice number with a suffix, a debt payable only to another party, an amount where a
payee would be, and a due date printed beside other labels with no colons."""

import pytest

from invoice_agents.domain import FlagCode, Outcome
from invoice_agents.orchestrator import Pipeline, reading_gaps
from invoice_agents.store import Reference

ITEMS = "  GadgetX    qty: 2    unit price: $750.00\n"


def body(number, date="2026-06-02", due="Due Date: 2026-07-02\n", items=ITEMS, total="1,500.00", note="", top=""):
    return (
        f"{top}INVOICE\n\nVendor: Gadgets Co.\nInvoice Number: {number}\nDate: {date}\n{due}Payment Terms: Net 30\n\n"
        f"Items:\n{items}\nTotal Amount: ${total}\n{note}\n"
    )


def run(inventory, ledger, tmp_path, text, name):
    path = tmp_path / name
    path.write_text(text)
    return Pipeline(Reference(inventory), ledger).run(path)


def codes(r):
    return {f.code for f in r.flags}


def test_a_renumbered_copy_of_a_paid_invoice_is_held_however_long_after(inventory, ledger, tmp_path):
    first = run(inventory, ledger, tmp_path, body("GC-5100"), "a.txt")
    assert first.outcome is Outcome.PAID
    late = run(inventory, ledger, tmp_path, body("GC-5177", date="2026-09-30", due=""), "b.txt")
    assert late.outcome is Outcome.HELD and FlagCode.POSSIBLE_DUPLICATE in codes(late)


def test_the_same_goods_months_later_from_an_unpaid_earlier_invoice_is_still_a_new_order(inventory, ledger, tmp_path):
    held = run(inventory, ledger, tmp_path, body("GC-5100", due=""), "a.txt")
    assert held.outcome is Outcome.HELD
    later = run(inventory, ledger, tmp_path, body("GC-5177", date="2026-09-30"), "b.txt")
    assert FlagCode.POSSIBLE_DUPLICATE not in codes(later)


@pytest.mark.parametrize("number", ["GC-5100-R", "GC-5100-2", "GC-5100 reminder", "GC-5100/A"])
def test_an_invoice_number_with_a_suffix_is_a_copy_or_revision_of_the_paid_one(inventory, ledger, tmp_path, number):
    assert run(inventory, ledger, tmp_path, body("GC-5100"), "a.txt").outcome is Outcome.PAID
    copy = run(inventory, ledger, tmp_path, body(number, date="2026-08-20"), "b.txt")
    assert copy.outcome is not Outcome.PAID  # 'GC-5100 reminder' is read as GC-5100 itself: a copy, rejected
    assert codes(copy) & {FlagCode.POSSIBLE_DUPLICATE, FlagCode.DUPLICATE_INVOICE}
    other = body(number, date="2026-08-20", items="  GadgetX    qty: 1    unit price: $750.00\n", total="750.00")
    changed = run(inventory, ledger, tmp_path, other, "c.txt")
    assert changed.outcome is Outcome.HELD and FlagCode.REVISED_INVOICE in codes(changed)


def test_a_longer_number_is_not_a_suffix(inventory, ledger, tmp_path):
    assert run(inventory, ledger, tmp_path, body("GC-51"), "a.txt").outcome is Outcome.PAID
    other = body("GC-5100", items="  GadgetX    qty: 1    unit price: $750.00\n", total="750.00")
    assert run(inventory, ledger, tmp_path, other, "b.txt").outcome is Outcome.PAID


@pytest.mark.parametrize(
    "note",
    [
        "This account is payable only to North Ridge Funding LLC.",
        "Remit all payments to Harbor Trade Finance Inc.",
        "Assignment notice: this invoice is payable solely to\nCopper Lane Capital LLC, PO Box 12, Reno NV. Thank you.",
    ],
)
def test_payable_only_to_another_party_is_a_payee_and_holds(inventory, ledger, tmp_path, note):
    r = run(inventory, ledger, tmp_path, body("GC-5200", note=note), "a.txt")
    assert r.outcome is Outcome.HELD and FlagCode.PAYEE_MISMATCH in codes(r)
    assert "PO Box" not in r.invoice.payee and "," not in r.invoice.payee


def test_an_amount_after_please_remit_is_an_amount_not_a_payee(inventory, ledger, tmp_path):
    r = run(
        inventory, ledger, tmp_path, body("GC-5300", note="PLEASE REMIT: $9,500.00 (fees agreed by phone)"), "a.txt"
    )
    assert r.outcome is Outcome.HELD and r.invoice.payee is None
    assert FlagCode.TOTAL_MISMATCH in codes(r) and "$9,500.00" in r.reason


def test_a_due_date_beside_other_labels_with_no_colons_is_read(inventory, ledger, tmp_path):
    top = (
        " INVOICE NO   GC-5400          INVOICE DATE   06/02/2026\n"
        " TERMS        Net 30           DUE DATE       07/02/2026\n\n"
    )
    text = top + "Vendor: Gadgets Co.\n\nItems:\n" + ITEMS + "\nTotal Amount: $1,500.00\n"
    r = run(inventory, ledger, tmp_path, text, "a.txt")
    assert str(r.invoice.due_date) == "2026-07-02" and r.invoice.payment_terms == "Net 30"


@pytest.mark.parametrize("due", ["Please pay by: 07/02/2026\n", "Payment due within 30 days (July 2, 2026).\n"])
def test_a_due_date_in_a_request_to_pay_is_read(inventory, ledger, tmp_path, due):
    r = run(inventory, ledger, tmp_path, body("GC-5500", due=due), "a.txt")
    assert str(r.invoice.due_date) == "2026-07-02"


def test_a_missing_due_date_that_would_hold_is_a_reading_gap_even_with_terms(inventory, ledger, tmp_path):
    r = run(inventory, ledger, tmp_path, body("GC-5600", due=""), "a.txt")
    assert FlagCode.MISSING_DUE_DATE in codes(r) and "due_date" in reading_gaps(r.invoice)
    receipt = body("GC-5601", due="").replace("Net 30", "Due on receipt")
    r = run(inventory, ledger, tmp_path, receipt, "b.txt")
    assert FlagCode.MISSING_DUE_DATE not in codes(r) and "due_date" not in reading_gaps(r.invoice)


@pytest.mark.parametrize("heading", ["SECOND REMINDER", "PAST DUE NOTICE", "Final notice"])
def test_a_reminder_for_another_invoice_number_is_held_even_on_an_empty_ledger(inventory, ledger, tmp_path, heading):
    note = "Our records show invoice GC-5100 dated 2026-04-02 is unpaid. Please remit now."
    r = run(inventory, ledger, tmp_path, body("GC-5100-R2", top=heading + "\n\n", note=note), "a.txt")
    assert r.outcome is Outcome.HELD and FlagCode.NOT_A_BILL in codes(r) and "GC-5100" in r.reason


def test_a_reminder_that_cites_only_its_own_number_is_not_held_for_it(inventory, ledger, tmp_path):
    note = "Reminder: invoice GC-5700 is due on 2026-07-02."
    r = run(inventory, ledger, tmp_path, body("GC-5700", note=note), "a.txt")
    assert FlagCode.NOT_A_BILL not in codes(r)
