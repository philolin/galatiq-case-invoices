# Hand check of every dev invoice

Written on 2026-12-17 from the raw files in `data/invoices/`, before reading `eval/gold.json` or any pipeline output.
Each row is the answer I expect a careful AP clerk to reach. Arithmetic was redone by hand.

Reference data: inventory stock WidgetA 15, WidgetB 10, GadgetX 5, FakeItem 0; catalog prices $250 / $500 / $750.
Approval tiers: under $5,000 auto, $5,000 to $25,000 VP, over $25,000 CFO. A clean invoice in the VP tier is paid
after the simulated VP review. Files run in name order, so the first copy of a document is the original.

Stock is checked per invoice, not drawn down across invoices. The case brief describes each invoice against the
starting stock (for example "INV-1002 requests 20 GadgetX, only 5 in stock"), and nothing in the data records receipts.

## Policy I applied

- **Paid**: every field reads cleanly, vendor is approved, items are in the catalog at catalog price, quantities fit stock, the math adds up, terms make sense, USD.
- **Held for review**: something a person can fix or confirm (stock shortfall, math off, price above catalog, foreign currency, unknown item from a known vendor, a revision of a paid invoice).
- **Rejected**: nothing to fix because the invoice should never be paid (fraud signals, invalid data such as negative quantities, a vendor and products we have never dealt with, an extra copy of a document already processed).

## Expected answers

| File | Vendor | Date / due | Lines (qty x price) | Subtotal / tax / total | Decision | Reason |
|---|---|---|---|---|---|---|
| invoice_1001.txt | Widgets Inc. | 2026-01-15 / 2026-02-01, Net 15 | WidgetA 10 x 250, WidgetB 5 x 500 | 5,000 / 0 / 5,000 | Paid | Clean. Exactly $5,000 so VP tier, VP approves. Due date is 2 days after Net 15, which is fine. |
| invoice_1002.txt | Gadgets Co. | 2026-01-30 / 2026-01-30, Net 30 | GadgetX 20 x 750 | none / none / 15,000 | Held | 20 GadgetX billed, 5 in stock. Due the day it was issued although terms are Net 30. Labels are misspelled but every value is readable. |
| invoice_1003.txt | Fraudster LLC | 2026-01-20 / "yesterday", Immediate | FakeItem 100 x 1,000 | none / none / 100,000 | Rejected | Unknown vendor, FakeItem has zero stock and no price, "due yesterday", urgency and wire-transfer pressure. Classic fraud. |
| invoice_1004.json | Precision Parts Ltd. | 2026-01-22 / 2026-02-22, Net 30 | WidgetA 3 x 250, WidgetB 2 x 500 | 1,750 / 140 (8%) / 1,890 | Paid | Clean, under $5K. |
| invoice_1004_revised.json | Precision Parts Ltd. | 2026-01-22 / 2026-02-22, Net 30 | + GadgetX 5 x 750 | 5,500 / 440 / 5,940 | Held | Revision R1 of INV-1004, which was already paid $1,890. Paying $5,940 would pay the first $1,890 twice. Reviewer confirms the PO amendment and pays only the $4,050 difference. |
| invoice_1005.json | Global Supply Chain Partners | 2026-01-18 / 2026-03-18, Net 60 | WidgetA 14, GadgetX 8, WidgetB 10 | 14,500 / 725 (5%) / 15,225 | Held | 8 GadgetX billed, 5 in stock. (Side note: the remit address is 1600 Pennsylvania Ave, which a reviewer should notice; the pipeline has no address master to check it.) |
| invoice_1006.csv | Acme Industrial Supplies | 2026-01-25 / 2026-02-10, Net 15 | WidgetA 5, WidgetB 3 | 2,750 / 0 / 2,750 | Paid | Clean, under $5K. |
| invoice_1007.csv | MegaWidgets Corp | 2026-01-28 / 2026-02-28 | WidgetA 20, WidgetB 15, GadgetX 3 | 14,750 / 885 (6%) / 15,525 | Held | WidgetA 20 vs 15 and WidgetB 15 vs 10 in stock. Subtotal + tax is 15,635, the invoice says 15,525 ($110 short). |
| invoice_1008.txt | NoProd Industries | 2026-01-10 / 2026-01-20 | SuperGizmo 12 x 400, MegaSprocket 6 x 850 | none / none / 9,900 | Rejected | Vendor is not one we use and neither product exists in our catalog. Nothing to receive against. |
| invoice_1009.json | (blank) | 2026-01-15 / none | WidgetA -5 x 250, WidgetB 2 x 500 | 1,000 / 0 / -250 | Rejected | Negative quantity, negative total, no vendor, no due date. Not a payable invoice. Lines actually sum to -250, not the stated 1,000. |
| invoice_1010.txt | Consolidated Materials Group | 2026-01-27 / 2026-02-26, Net 30 | WidgetA 8, WidgetB 4, GadgetX 2, WidgetA (rush) 4 x 300 | 6,700 / 335 / 7,185 incl. 150 shipping | Held | The rush WidgetA line is $300, 20% over the $250 catalog price. Math is right and WidgetA totals 12 of 15 in stock. Reviewer confirms the rush order was requested. |
| invoice_1011.pdf | Summit Manufacturing Co. | 2026-01-20 / 2026-02-20 | WidgetA 6, WidgetB 3 | none / none / 3,000 | Paid | Clean, under $5K. The PDF prints no subtotal, tax or terms; the lines still add to the total. |
| invoice_1011.txt | Summit Manufacturing Co. | same | same | 3,000 / 0 / 3,000 | Rejected | Second copy of INV-1011, already paid from the PDF. |
| invoice_1012.pdf | QuickShip Distributers (formerly FastShip Ltd.) | 2026-01-26 (printed "2O26") / 2026-02-25, Net 30 | WidgetA 12, WidgetB 7, GadgetX 4 | 9,500 / 475 (5%) / 9,975 | Paid | Scan errors ("2O26", "$3,500.O0", "Widget A") repair to unambiguous values that the math confirms. Vendor is our approved QuickShip Distributors under its known former name, and payment goes to the bank details on file, not to anything printed on the invoice. All checks pass; VP tier, VP approves. |
| invoice_1012.txt | same | same | same | same | Rejected | Second copy of INV-1012, already paid from the PDF. |
| invoice_1013.json | Atlas Industrial Supply | 2026-01-24 / 2026-03-24, Net 60 | 8 lines: WidgetA 22, WidgetB 18, GadgetX 9 in total | 21,040 / 1,472.80 (7%) / 22,562.80 | Held | Combined lines exceed stock on all three items (22/15, 18/10, 9/5). Subtotal + tax is 22,512.80, the total is $50 more. "Replacement" and "Sample" lines are billed at full price. |
| invoice_1013.pdf | same | same | same | same | Rejected | Second copy of INV-1013, which is already held for review. |
| invoice_1014.xml | TechParts International | 2026-01-26 / 2026-02-26, Net 30 | WidgetA 4 x 225, WidgetB 6 x 475 | 3,750 / 375 (10%) / 4,125 EUR | Held | Billed in euros. No exchange rate offline, so treasury converts and confirms before payment. |
| invoice_1015.csv | Reliable Components Inc. | 2026-01-29 / 2026-02-28, no terms printed | WidgetA 10, WidgetB 5, GadgetX 2 | 6,500 / 0 / 6,500 | Paid | Clean. VP tier, VP approves. |
| invoice_1016.json | Widgets Inc. | 2026-01-27 / 2026-02-27, Net 30 | WidgetA 4, WidgetB 2, WidgetC 3 x 350 | 3,050 / 183 (6%) / 3,233 | Held | WidgetC is not in our catalog. The vendor is approved and the other lines are fine, so a reviewer either adds WidgetC or disputes that line. |

Totals: 6 paid ($29,115), 8 held, 6 rejected.

Correction after comparing with the old gold: I first wrote "Net 30" for invoice_1015.csv. The CSV prints no payment terms; the old gold was right.

## Gemini

Every value above came from reading the file directly. None needs a language model, so the default run makes no LLM call.
