# Expected answers for the sample invoices

The answer a careful AP clerk reaches for each file in `data/invoices/`, read from the raw file with the arithmetic
done by hand, and the policy behind it. `eval/gold.json` holds the same decisions and flags, and the tests, the
regression guards and the verify scorecard compare every run with this table.

## Reference data

- Inventory stock: WidgetA 15, WidgetB 10, GadgetX 5, FakeItem 0. Catalog prices: WidgetA $250, WidgetB $500,
  GadgetX $750. FakeItem has no price.
- Approval tiers: under $5,000 approved automatically, $5,000 to $25,000 VP, over $25,000 CFO. A clean invoice in
  the VP or CFO tier is paid after the simulated sign-off, which is a rule, not a person.

## Policy

An invoice ends in one of three states. The line between held and rejected is who can make the invoice payable:
held when someone at Acme can, rejected when only a corrected invoice from the vendor can.

- **Paid**: every field reads cleanly, the vendor is approved, every item is in the catalog at exactly the catalog
  price, each quantity fits stock, the math adds up, the terms make sense, and the currency is USD.
- **Held** for a named team: something a person here can fix or confirm. This covers a stock shortfall on a product
  we buy, a price that differs from the catalog, a foreign currency, an unknown item from a known vendor, a vendor
  name that does not exactly match the vendor list, letters printed where digits belong, math that does not add up
  on a text or PDF invoice, a revision of an earlier invoice, and an original whose revision is in the same batch.
- **Rejected**: nothing anyone here can fix, because the invoice as sent should never be paid. This covers an
  invoice that bills only things we do not buy, invalid data such as negative quantities, math that does not add up
  on a CSV, JSON or XML invoice, and an extra copy of a document already processed.

The rules behind those lists:

1. **Batch order.** Files run in name order, so the first copy of a document is the original. Before any file is
   decided, the batch is grouped by vendor and invoice number.
2. **Revisions.** When an original and its revision are in the same batch, both are held
   (`SUPERSEDED_BY_REVISION` on the original, `REVISED_INVOICE` on the revision). Paying the original because its
   file name sorts first pays a version the vendor already replaced. Purchasing confirms which version stands, then
   one version is paid.
3. **Stock.** Stock is checked per invoice against the starting stock, not drawn down across invoices. The brief
   describes each invoice against the starting stock (for example "INV-1002 requests 20 GadgetX, only 5 in stock")
   and lists INV-1001, 1004 and 1006 as passing, although together they bill 18 WidgetA against 15.
4. **Shortfall or rejection.** A shortfall on WidgetA, WidgetB or GadgetX is a quantity question about something
   we buy, and the brief calls the legacy inventory "inconsistent", so a person checks it. The data has no purchase
   orders or goods receipts, so a held shortfall means "a person confirms the quantity before paying", never "pay
   for what arrived". FakeItem is rejected because it has no price, so no quantity of it is payable. Stock 0 alone
   does not reject: a priced product at zero stock is held like any other shortfall.
5. **Prices.** A unit price must match the catalog exactly. A cent over or a discount below raises
   `PRICE_VARIANCE` and holds the invoice.
6. **Vendors.** A vendor name must match the vendor list exactly, ignoring case and punctuation. The invoice cannot
   vouch for itself: a misspelled name plus "formerly ..." printed on the same document is how vendor impersonation
   looks, so Security confirms the change with the vendor through our own records before the first payment. The
   repository holds no bank details, so no decision rests on "bank details on file".
7. **Scan errors.** Letters printed where digits belong (`2O26`, `$3,500.O0`) are repaired and flagged
   `OCR_CORRECTION`, and the invoice is held: a person confirms the repaired values against the document, even
   when the math agrees. Spacing such as "Widget A" is not a scan error.
8. **Terms.** A due date earlier than the payment terms allow is held (`DUE_BEFORE_TERMS`). Missing payment terms
   on an otherwise clean invoice are a note only (`MISSING_PAYMENT_TERMS`). "Due on receipt" counts as a due date.
9. **Currency.** A non-USD invoice is held for Treasury, which converts and confirms. There is no exchange rate
   offline.
10. **Math errors.** A line, subtotal, tax or total that contradicts the invoice's own figures is rejected when the
    file is CSV, JSON or XML, because those figures are read field by field and only the vendor can correct them.
    The same error on a text or PDF invoice is held, because a person compares our reading with the document first.
    It is also held when anything else casts doubt on the figures or could explain the gap: an unclear reading, a
    scan error, a credit memo, signs of fraud or pressure, an amount in words that disagrees, charges far above the
    goods, or a possible duplicate.
11. **Corrected invoices.** A corrected invoice for an invoice number whose earlier versions were all rejected, and
    none paid, is judged on its own like a new invoice. An exact copy of it is still rejected as a duplicate.
12. **No language model needed.** Every value in the table below is printed in the file, so the default run makes
    no LLM call.

## Expected answers

The Flags column lists every check the invoice must raise, and no more.

| File | Vendor | Date / due | Lines (qty x price) | Subtotal / tax / total | Decision | Flags | Reason |
|---|---|---|---|---|---|---|---|
| invoice_1001.txt | Widgets Inc. | 2026-01-15 / 2026-02-01, Net 15 | WidgetA 10 x 250, WidgetB 5 x 500 | 5,000 / 0 / 5,000 | Paid | none | Clean. Exactly $5,000 so VP tier, VP approves. Due date is 2 days after Net 15, which is fine. |
| invoice_1002.txt | Gadgets Co. | 2026-01-30 / 2026-01-30, Net 30 | GadgetX 20 x 750 | none / none / 15,000 | Held | `DUE_BEFORE_TERMS`, `QTY_EXCEEDS_STOCK` | 20 GadgetX billed, 5 in stock. Due the day it was issued although terms are Net 30. Labels are misspelled but every value is readable. |
| invoice_1003.txt | Fraudster LLC | 2026-01-20 / "yesterday", Immediate | FakeItem 100 x 1,000 | none / none / 100,000 | Rejected | `FRAUD_SIGNALS`, `OUT_OF_STOCK`, `UNKNOWN_VENDOR`, `UNPARSEABLE_DATE` | Unknown vendor, FakeItem is listed with no price (not a product we buy), "due yesterday", urgency and wire-transfer pressure. Classic fraud. |
| invoice_1004.json | Precision Parts Ltd. | 2026-01-22 / 2026-02-22, Net 30 | WidgetA 3 x 250, WidgetB 2 x 500 | 1,750 / 140 (8%) / 1,890 | Held | `SUPERSEDED_BY_REVISION` | Clean on its own, but revision R1 of the same invoice (invoice_1004_revised.json) is in this batch. Paying the original first and then holding the revision pays a version that was already replaced. Neither is paid until Purchasing confirms which version stands. |
| invoice_1004_revised.json | Precision Parts Ltd. | 2026-01-22 / 2026-02-22, Net 30 | + GadgetX 5 x 750 | 5,500 / 440 / 5,940 | Held | `REVISED_INVOICE` | Revision R1 of INV-1004, adding 5 GadgetX ($3,750 + tax). The original is in the same batch and is held too, so nothing for INV-1004 has been paid. Purchasing confirms the PO amendment, then one version is paid. |
| invoice_1005.json | Global Supply Chain Partners | 2026-01-18 / 2026-03-18, Net 60 | WidgetA 14, GadgetX 8, WidgetB 10 | 14,500 / 725 (5%) / 15,225 | Held | `QTY_EXCEEDS_STOCK` | 8 GadgetX billed, 5 in stock. (Side note: the remit address is 1600 Pennsylvania Ave, which a reviewer should notice; the pipeline has no address master to check it.) |
| invoice_1006.csv | Acme Industrial Supplies | 2026-01-25 / 2026-02-10, Net 15 | WidgetA 5, WidgetB 3 | 2,750 / 0 / 2,750 | Paid | none | Clean, under $5K. |
| invoice_1007.csv | MegaWidgets Corp | 2026-01-28 / 2026-02-28 | WidgetA 20, WidgetB 15, GadgetX 3 | 14,750 / 885 (6%) / 15,525 | Rejected | `MISSING_PAYMENT_TERMS`, `QTY_EXCEEDS_STOCK`, `TOTAL_MISMATCH` | Subtotal + tax is 15,635, the CSV says 15,525 ($110 short), so only a corrected invoice from the vendor can be paid. It would also be held for stock: WidgetA 20 vs 15 and WidgetB 15 vs 10. |
| invoice_1008.txt | NoProd Industries | 2026-01-10 / 2026-01-20 | SuperGizmo 12 x 400, MegaSprocket 6 x 850 | none / none / 9,900 | Rejected | `MISSING_PAYMENT_TERMS`, `NO_CATALOG_ITEMS`, `UNKNOWN_ITEM`, `UNKNOWN_VENDOR` | Vendor is not one we use and neither product exists in our catalog (the case lists INV-1008 under "item not in database at all", so each unknown product is flagged too). Nothing to receive against. |
| invoice_1009.json | (blank) | 2026-01-15 / none | WidgetA -5 x 250, WidgetB 2 x 500 | 1,000 / 0 / -250 | Rejected | `MISSING_DUE_DATE`, `MISSING_PAYMENT_TERMS`, `MISSING_VENDOR`, `NEGATIVE_TOTAL`, `NONPOSITIVE_QUANTITY`, `SUBTOTAL_MISMATCH`, `TOTAL_MISMATCH` | Negative quantity, negative total, no vendor, no due date. Not a payable invoice. Lines actually sum to -250, not the stated 1,000. |
| invoice_1010.txt | Consolidated Materials Group | 2026-01-27 / 2026-02-26, Net 30 | WidgetA 8, WidgetB 4, GadgetX 2, WidgetA (rush) 4 x 300 | 6,700 / 335 / 7,185 incl. 150 shipping | Held | `PRICE_VARIANCE` | The rush WidgetA line is $300, 20% over the $250 catalog price. Math is right and WidgetA totals 12 of 15 in stock. Reviewer confirms the rush order was requested. |
| invoice_1011.pdf | Summit Manufacturing Co. | 2026-01-20 / 2026-02-20 | WidgetA 6, WidgetB 3 | none / none / 3,000 | Paid | `MISSING_PAYMENT_TERMS` | Clean, under $5K. The PDF prints no subtotal, tax or terms; the lines still add to the total. |
| invoice_1011.txt | Summit Manufacturing Co. | same | same | 3,000 / 0 / 3,000 | Rejected | `DUPLICATE_INVOICE` | Second copy of INV-1011, already paid from the PDF. |
| invoice_1012.pdf | QuickShip Distributers (formerly FastShip Ltd.) | 2026-01-26 (printed "2O26") / 2026-02-25, Net 30 | WidgetA 12, WidgetB 7, GadgetX 4 | 9,500 / 475 (5%) / 9,975 | Held | `OCR_CORRECTION`, `VENDOR_NAME_MISMATCH` | Letters printed where digits belong ("2O26", "$3,500.O0"). The repaired values add up, but a person confirms them against the document before any payment. "Widget A" and "Gadget X" are spacing, not scan errors. "QuickShip Distributers" matches no approved vendor exactly, and the only support for treating it as QuickShip Distributors is the invoice's own "(formerly FastShip Ltd.)" line: a misspelled name plus a self-declared rename is the vendor-impersonation pattern. Security confirms with the vendor through our own records. |
| invoice_1012.txt | same | same | same | same | Rejected | `DUPLICATE_INVOICE`, `OCR_CORRECTION`, `VENDOR_NAME_MISMATCH` | Second copy of INV-1012, which is already held for review. |
| invoice_1013.json | Atlas Industrial Supply | 2026-01-24 / 2026-03-24, Net 60 | 8 lines: WidgetA 22, WidgetB 18, GadgetX 9 in total | 21,040 / 1,472.80 (7%) / 22,562.80 | Rejected | `QTY_EXCEEDS_STOCK`, `TOTAL_MISMATCH`, `PRICE_VARIANCE` | Subtotal + tax is 22,512.80, the JSON total is $50 more, so only a corrected invoice from the vendor can be paid. Combined lines also exceed stock on all three items (22/15, 18/10, 9/5). "Replacement" and "Sample" lines are billed at full price. |
| invoice_1013.pdf | same | same | same | same | Rejected | `DUPLICATE_INVOICE`, `QTY_EXCEEDS_STOCK`, `TOTAL_MISMATCH`, `PRICE_VARIANCE` | Second copy of INV-1013, which is already rejected. |
| invoice_1014.xml | TechParts International | 2026-01-26 / 2026-02-26, Net 30 | WidgetA 4 x 225, WidgetB 6 x 475 | 3,750 / 375 (10%) / 4,125 EUR | Held | `NON_USD_CURRENCY` | Billed in euros. No exchange rate offline, so treasury converts and confirms before payment. |
| invoice_1015.csv | Reliable Components Inc. | 2026-01-29 / 2026-02-28, no terms printed | WidgetA 10, WidgetB 5, GadgetX 2 | 6,500 / 0 / 6,500 | Paid | `MISSING_PAYMENT_TERMS` | Clean. VP tier, VP approves. |
| invoice_1016.json | Widgets Inc. | 2026-01-27 / 2026-02-27, Net 30 | WidgetA 4, WidgetB 2, WidgetC 3 x 350 | 3,050 / 183 (6%) / 3,233 | Held | `UNKNOWN_ITEM` | WidgetC is not in our catalog. The vendor is approved and the other lines are fine, so a reviewer either adds WidgetC or disputes that line. |

Totals: 4 paid ($17,250), 8 held, 8 rejected.
