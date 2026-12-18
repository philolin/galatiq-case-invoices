"""A value read from the document must sit where its field belongs: the vendor is never the buyer or a name in
its Bill-to block, and an item is never a bank detail. LLM readings that fail this are not used; rules readings that
fail it are read again by the LLM when one is on."""

from invoice_agents.agents import line_grounded, misplaced, reconcile, vendor_grounded
from invoice_agents.domain import Invoice, LineItem


def test_the_vendor_is_never_the_buyer_or_a_name_in_its_bill_to_block():
    text = "Summit Manufacturing Co.\nInvoice 114\n\nBill To:\nAcme Corp\nAttn: Rosa Delgado\n1 Main St\n"
    assert vendor_grounded("Summit Manufacturing Co.", text)
    assert not vendor_grounded("Acme Corp", text)
    assert not vendor_grounded("Rosa Delgado", text)
    assert vendor_grounded("Widgets Inc.", "From: Widgets Inc.    Bill to: Acme Corp")
    assert not vendor_grounded("Gadgets Co.", text)  # not printed at all


def test_a_line_item_must_sit_on_an_item_line_not_a_bank_line():
    text = "WidgetB   6   500.00   3,000.00\nIBAN DE89 3704 0044 0532 0130 00\n"
    item = LineItem(description="WidgetB", sku="WidgetB", quantity=6, unit_price=500)
    iban = LineItem(description="IBAN DE89 3704 0044", sku="IBANDE8937040044", quantity=532, unit_price=130)
    wrong_qty = LineItem(description="WidgetB", sku="WidgetB", quantity=60, unit_price=500)
    assert line_grounded(item, text)
    assert not line_grounded(iban, text)
    assert not line_grounded(wrong_qty, text)


def test_a_rules_reading_from_the_wrong_place_is_read_again_and_a_well_placed_llm_reading_wins():
    text = (
        "Summit Manufacturing Co.\nInvoice 114\n\nBill To:\nAcme Corp\n\nWidgetB   6   500.00   3,000.00\n"
        "IBAN DE89 3704 0044 0532 0130 00\n"
    )
    iban = LineItem(description="IBAN DE89 3704 0044", sku="IBANDE8937040044", quantity=532, unit_price=130)
    det = Invoice(vendor_name="Acme Corp", line_items=[iban])
    assert misplaced(det, text) == ["vendor_name", "line_items"]
    widget = LineItem(description="WidgetB", sku="WidgetB", quantity=6, unit_price=500)
    merged, _, flags = reconcile(det, Invoice(vendor_name="Summit Manufacturing Co.", line_items=[widget]), text)
    assert merged.vendor_name == "Summit Manufacturing Co." and merged.line_items == [widget] and flags == []
    # an LLM reading that is no better leaves the rules reading as it was
    merged, _, _ = reconcile(det, Invoice(vendor_name="Acme Corp", line_items=[iban]), text)
    assert merged.vendor_name == "Acme Corp" and merged.line_items == [iban]
