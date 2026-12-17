"""Layouts real vendors use, each read from text made up for the test."""

from datetime import date
from decimal import Decimal

import pytest

from invoice_agents.ingest import parse, parse_csv, parse_text, read_document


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


def test_a_forwarded_email_is_from_the_original_sender():
    inv = parse_text(
        "From: Lee Park <lpark@buyer.example>\nSent: Friday, March 6, 2026 8:00 AM\nSubject: FW: bill\n\n"
        "Please pay this one.\n\n---------- Forwarded message ---------\n"
        "From: Orchard Valves Billing <ar@orchard.example>\nDate: Thu, 5 Mar 2026 16:00:00 -0500\n"
        "Subject: Invoice OV-311\n\nInvoice No: OV-311\nTotal: $90.00\n"
    )
    assert (inv.vendor_name, inv.invoice_date) == ("Orchard Valves", date(2026, 3, 5))


def test_the_name_at_the_top_of_the_page_is_the_vendor():
    inv = parse_text("Lakeside Pump Works\nInvoice No: LP-12\nTotal: $300.00\n")
    assert inv.vendor_name == "Lakeside Pump Works"


def test_a_row_of_column_headings_is_not_a_letterhead():
    inv = parse_text(
        "Invoice No: LP-13\n\nQty   Item      Price     Amount\n  2   WidgetA   $250.00   $500.00\nTotal: $500.00\n"
    )
    assert inv.vendor_name is None


def test_a_remit_to_block_names_the_payee_on_the_next_line():
    inv = parse_text("Invoice No: RT-5\nTotal: $80.00\n\nRemit To:\nCobalt Hinge Co.\nPO Box 12\nAkron, OH 44301\n")
    assert (inv.payee, inv.vendor_name) == ("Cobalt Hinge Co.", "Cobalt Hinge Co.")


def test_a_remit_to_line_names_the_vendor_when_nothing_else_does():
    inv = parse_text("Invoice No: RT-6\nTotal: $80.00\nRemit To: Cobalt Hinge Co.\n")
    assert inv.vendor_name == "Cobalt Hinge Co."


def test_a_line_item_whose_every_cell_is_labelled():
    inv = parse_text(
        "Invoice No: LB-1\nProduct: GadgetX   Qty: 2   Unit: $750.00   Ext: $1,500.00\n"
        "Item: Brass Elbow   Qty: 5   Price: $4.10   Total: $20.50\nTotal: $1,520.50\n"
    )
    assert items(inv) == [("GadgetX", 2, 750), ("BrassElbow", 5, Decimal("4.10"))]
    assert inv.total == Decimal("1520.50")


@pytest.mark.parametrize(
    ("sentence", "terms", "due"),
    [
        (
            "Please remit within 45 days; the balance is due within 45 days, that is by 2026-05-16.",
            "Net 45",
            "2026-05-16",
        ),
        ("This invoice is payable upon receipt.", "Immediate", None),
        ("Payment terms: Net 20 - kindly pay by April 21, 2026.", "Net 20", "2026-04-21"),
        ("Terms: net 10. Due 11 April 2026.", "Net 10", "2026-04-11"),
        ("Terms: Net 10 (due 04/11/2026)", "Net 10", "2026-04-11"),
    ],
)
def test_terms_and_due_dates_written_as_sentences(sentence, terms, due):
    inv = parse_text(f"Invoice No: TS-4\nInvoice Date: April 1, 2026\n{sentence}\nTotal: $10.00\n")
    assert inv.payment_terms == terms
    assert (str(inv.due_date) if inv.due_date else None) == due


def test_an_iso_date_does_not_decide_the_order_of_a_slash_date():
    inv = parse_text("Invoice No: TS-5\nInvoice Date: 2026-04-01\nTerms: Net 10\nDue Date: 04/11/2026\nTotal: $10.00\n")
    assert inv.due_date == date(2026, 4, 11)


@pytest.mark.parametrize(
    "line",
    [
        "Hex Bolt M8 x 40 @ 0.35 = 14.00",
        "Hex Bolt M8 ......... 40 pcs x $0.35 ......... $14.00",
        "  - 40 Hex Bolt M8 units at $0.35 each ...... $14.00",
        "* 40 Hex Bolt M8 at 0.35 each",
    ],
)
def test_line_items_written_as_prose(line):
    inv = parse_text(f"Invoice No: PR-9\n\n{line}\n\nTotal: $14.00\n")
    assert [(li.quantity, li.unit_price) for li in inv.line_items] == [(40, Decimal("0.35"))]
    assert inv.line_items[0].description.startswith("Hex Bolt M8")


def test_a_row_of_headings_with_one_unknown_heading_still_labels_the_row_below():
    inv = parse_text(
        "Invoice No.     Invoice Date     Account Code\nKT-5520         2026-05-04       CUST-88\nTotal: $5.00\n"
    )
    assert (inv.invoice_number, inv.invoice_date) == ("KT-5520", date(2026, 5, 4))


def test_a_table_row_printed_over_two_lines():
    inv = parse_text(
        "Invoice No: TL-2\n\n"
        "Description              Qty    Unit Price      Amount\n"
        "Copper Fitting 1/2in\n"
        "                          12        3.00        36.00\n"
        "Valve Seat\n"
        " (spare)                   2       10.00        20.00\n"
        "                       Subtotal                 56.00\n"
        "Total: $56.00\n"
    )
    assert items(inv) == [("CopperFitting1/2in", 12, 3), ("ValveSeat", 2, 10)]


def test_header_labels_printed_without_colons_between_pipes():
    inv = parse_text("Harbor Freightways\nbill no HF-2207 | dated 2026-09-03 | due by 2026-10-03\nTotal: $40.00\n")
    assert (inv.invoice_number, inv.invoice_date, inv.due_date) == (
        "HF-2207",
        date(2026, 9, 3),
        date(2026, 10, 3),
    )


def test_a_charge_in_the_item_table_repeated_under_the_subtotal_is_counted_once():
    inv = parse_text(
        "Invoice No: CH-3\n"
        "item              qty    price\n"
        "Pallet Jack        1     900.00\n"
        "delivery zone 2           45.00\n"
        "items total               900.00\n"
        "delivery                   45.00\n"
        "Total: 945.00\n"
    )
    assert inv.shipping == Decimal("45.00")


def test_an_accounting_export_with_columns_of_its_own(tmp_path):
    text = (
        "Pine Ridge Supply\nSales by Customer Detail\n\n"
        ",Type,Date,Num,Name,Memo,Item,Qty,Sales Price,Amount,Due Date\n"
        ",Invoice,2026-02-10,PR-881,Acme Corp,,Gasket Kit,4,12.50,50.00,2026-03-12\n"
        "Total PR-881,,,,,,,,,50.00,\n"
    )
    path = tmp_path / "export.csv"
    path.write_text(text)
    inv = parse_csv(read_document(path))
    assert (inv.invoice_number, inv.invoice_date, inv.due_date) == ("PR-881", date(2026, 2, 10), date(2026, 3, 12))
    assert items(inv) == [("GasketKit", 4, Decimal("12.50"))]
    assert inv.vendor_name == "Pine Ridge Supply"


def test_a_freight_row_in_the_item_table_is_a_charge():
    inv = parse_text(
        "Invoice No: FR-1\nItem            Qty   Price    Amount\nGasket Kit        4   12.50     50.00\n"
        "Freight           1    9.00      9.00\nTotal: $59.00\n"
    )
    assert (items(inv), inv.shipping) == ([("GasketKit", 4, Decimal("12.50"))], Decimal("9.00"))


def test_a_portal_json_export_with_its_own_key_names(tmp_path):
    path = tmp_path / "portal.json"
    path.write_text(
        '{"docNo": "QX-41", "supplier": {"legalName": "Quarry Tools Co."}, "issued": "2026-01-05T00:00:00Z",'
        ' "payBy": "2026-02-04", "termsText": "Net 30 days",'
        ' "lines": [{"sku": "Chisel Set", "units": 3, "unitCost": "20.00", "ext": "60.00"}], "amountDue": "60.00"}'
    )
    (inv,) = parse(read_document(path))
    assert (inv.invoice_number, inv.invoice_date, inv.payment_terms) == ("QX-41", date(2026, 1, 5), "Net 30")


@pytest.mark.parametrize("raw", ["2026-01-05T00:00:00Z", "2026-01-05T09:30:00+01:00", "2026-01-05 09:30"])
def test_a_timestamp_is_read_as_its_date(raw):
    from invoice_agents import normalize

    assert normalize.parse_date(raw) == date(2026, 1, 5)


def test_a_date_printed_beside_the_invoice_number_with_no_label_is_the_invoice_date():
    inv = parse_text("Fernwood Mills\nInvoice FM-310                    3 March 2026\n\nTotal: $70.00\n")
    assert (inv.invoice_number, inv.invoice_date) == ("FM-310", date(2026, 3, 3))


@pytest.mark.parametrize("printed", ["Gasket Kit std", "Gasket Kit standard"])
def test_the_standard_grade_word_after_an_item_name_is_not_part_of_it(printed):
    from invoice_agents import normalize

    assert normalize.item_keys(printed)[0] == "gasketkit"


def test_several_labels_on_one_line_separated_by_single_spaces():
    inv = parse_text(
        "Invoice No: GQ-4\nInvoice Date: March 3, 2026 Terms: Net 30 Due: April 2, 2026\n"
        "Item: Gasket Kit Qty: 4 Price: $12.50 Amount: $50.00\nTotal: $50.00\nNote: call at 10:30 re: dock\n"
    )
    assert (inv.invoice_date, inv.payment_terms, inv.due_date) == (date(2026, 3, 3), "Net 30", date(2026, 4, 2))
    assert items(inv) == [("GasketKit", 4, Decimal("12.50"))]
    assert inv.notes == "call at 10:30 re: dock"


def test_a_date_line_at_the_top_of_an_invoice_is_not_an_email_header():
    inv = parse_text("INVOICE\nDate: March 3, 2026   Due: April 2, 2026\nInvoice No: DT-1\nTotal: $5.00\n")
    assert (inv.invoice_date, inv.due_date) == (date(2026, 3, 3), date(2026, 4, 2))


@pytest.mark.parametrize(
    ("printed", "terms"), [("15 days net", "Net 15"), ("30 days", "Net 30"), ("2% 10, net 30", "Net 30")]
)
def test_terms_written_with_the_days_first(printed, terms):
    assert parse_text(f"Invoice No: TD-1\nTerms: {printed}\nTotal: $5.00\n").payment_terms == terms


@pytest.mark.parametrize("company", ["Brightline International", "Kestrel Logistics", "Orbit Components"])
def test_a_signature_company_without_a_legal_suffix_is_still_the_vendor(company):
    inv = parse_text(f"Invoice No: SG-2\nTotal: $9.00\n\nCheers,\nOla\n{company}\n")
    assert inv.vendor_name == company


@pytest.mark.parametrize(
    "line",
    ["Gasket Kit - 4 @ $12.50 = $50.00", "4 units of Gasket Kit at $12.50 each, total $50.00", "Gasket Kit 4 @ 12.50"],
)
def test_more_line_items_written_as_prose(line):
    inv = parse_text(f"Invoice No: PR-10\n\n{line}\n\nTotal: $50.00\n")
    assert items(inv) == [("GasketKit", 4, Decimal("12.50"))]


def test_an_amount_followed_by_a_sentence():
    inv = parse_text("Invoice No: AW-1\nAmount payable: $2,250.00, due net 30.\n")
    assert (inv.total, inv.payment_terms) == (Decimal("2250.00"), "Net 30")


def test_json_line_items_named_by_product_name(tmp_path):
    path = tmp_path / "inv.json"
    path.write_text(
        '{"invoiceNumber": "PN-1", "lineItems": [{"productName": "Gasket Kit", "quantity": 4, "unitPrice": 12.5}],'
        ' "totals": {"grandTotal": 50.0}}'
    )
    (inv,) = parse(read_document(path))
    assert items(inv) == [("GasketKit", 4, Decimal("12.50"))]


@pytest.mark.parametrize(
    ("line", "price"),
    [("Gasket Kit (qty 4) .......... $50.00", None), ("Gasket Kit (4 @ $12.50) $50.00", Decimal("12.50"))],
)
def test_a_quantity_in_parentheses_after_the_item(line, price):
    inv = parse_text(f"Invoice No: PQ-1\n\n{line}\n\nTotal: $50.00\n")
    assert [(li.sku, li.quantity, li.unit_price, li.amount) for li in inv.line_items] == [
        ("GasketKit", 4, price, Decimal("50.00"))
    ]


def test_more_column_heading_names():
    inv = parse_text(
        "Invoice No: CN-7\nItem #    Description     Qty Shipped   U/M   Unit Cost   Extension\n"
        "GK-12     Gasket Kit                4   EA        12.50       50.00\nTotal: $50.00\n"
    )
    assert items(inv) == [("GK12", 4, Decimal("12.50"))]


def test_a_due_line_that_gives_terms_instead_of_a_date():
    inv = parse_text("Invoice No: DR-1\nInvoice Date: 2026-07-14\nPayment Due: upon receipt\nTotal: $5.00\n")
    assert (inv.payment_terms, inv.due_date, inv.unparsed) == ("Immediate", None, {})


def test_a_date_followed_by_more_text_on_its_line():
    inv = parse_text("Invoice No: DL-1\nInvoice Date: 2026-10-02 Terms Net 30 Due 2026-11-01\nTotal: $5.00\n")
    assert (inv.invoice_date, inv.unparsed) == (date(2026, 10, 2), {})


def test_header_fields_separated_by_slashes():
    inv = parse_text("Fernwood Mills\nInvoice FM-9 / Date 2026-10-02 / Terms Net 30 / Due 2026-11-01\nTotal: $5.00\n")
    assert (inv.invoice_number, inv.invoice_date, inv.payment_terms, inv.due_date) == (
        "FM-9",
        date(2026, 10, 2),
        "Net 30",
        date(2026, 11, 1),
    )


def test_an_invoice_due_date_label_is_the_due_date_and_invoice_amount_the_total():
    inv = parse_text(
        "Invoice No: IA-1\nInvoice Date: 2026-09-15\nInvoice Due Date: 2026-10-15\nInvoice Amount: $5.00\n"
    )
    assert (inv.invoice_date, inv.due_date, inv.total) == (date(2026, 9, 15), date(2026, 10, 15), Decimal("5.00"))


@pytest.mark.parametrize("raw", ["Sept 4, 2026", "Sept. 4, 2026", "4 Sept 2026"])
def test_the_four_letter_september_abbreviation(raw):
    from invoice_agents import normalize

    assert normalize.parse_date(raw) == date(2026, 9, 4)


def test_an_export_whose_invoice_number_column_is_headed_invoice(tmp_path):
    path = tmp_path / "export.csv"
    path.write_text(
        "Vendor,Invoice,Date,Description,Quantity,Rate,Amount\n"
        "Pine Ridge Supply,PR-9,2026-09-20,Gasket Kit,4,12.50,50.00\n,,,,,Total,50.00\n"
    )
    inv = parse_csv(read_document(path))
    assert (inv.invoice_number, inv.vendor_name, inv.total) == ("PR-9", "Pine Ridge Supply", Decimal("50.00"))


@pytest.mark.parametrize("line", ["Gasket Kit, qty 4, $12.50 each, $50.00", "- Gasket Kit, quantity 4, at 12.50"])
def test_a_line_item_written_as_a_comma_list(line):
    inv = parse_text(f"Invoice No: CL-1\n\n{line}\n\nTotal: $50.00\n")
    assert items(inv) == [("GasketKit", 4, Decimal("12.50"))]
