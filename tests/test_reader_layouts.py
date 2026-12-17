"""Layouts real vendors use, each read from text made up for the test."""

from invoice_agents.ingest import parse_text


def items(inv):
    return [(li.sku, li.quantity, li.unit_price) for li in inv.line_items]


def test_the_company_in_a_signature_is_the_vendor_not_the_person_who_signed():
    inv = parse_text(
        "Invoice No: BX-79\nTotal: $120.00\n\nKind regards,\nMorgan Ellery\nCollections\nNorthgate Fasteners Ltd\n"
        "+1 555 0100\n"
    )
    assert inv.vendor_name == "Northgate Fasteners Ltd"


def test_a_company_beside_a_role_in_a_signature_line_is_the_vendor():
    inv = parse_text("Invoice No: BX-80\nTotal: $120.00\n\nBest,\nSam Ruiz\nBluefin Corp | Billing Desk\n")
    assert inv.vendor_name == "Bluefin Corp"
