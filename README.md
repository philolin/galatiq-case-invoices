# Acme invoice pipeline

Acme pays its suppliers from invoices that arrive as PDFs, text, JSON, CSV and XML, many with typos, missing data
or signs of fraud ([the brief](docs/CASE.md)). This system reads each invoice, checks it against inventory and the
vendor list, and ends it in one of three states.

- **Paid** once, when every check passes.
- **Held** for a named team, with the one thing that team must check.
- **Rejected**, when the invoice should never be paid.

A reviewer answers the held invoices on the same results page, paying or rejecting each one beside the original
file.

[![Demo: run the pipeline, open the results page, step through invoices beside the original files, and pay a held one](docs/demo/demo.gif)](docs/demo/demo.mp4)

The demo has no sound. Select it to open the full-quality video ([demo.mp4](docs/demo/demo.mp4)).

## Run it

You need Python 3.11 or newer. The first run installs into `.venv`, which needs the internet once. After that,
nothing touches the network and no API key is needed.

```bash
./run.sh
```

This decides every invoice in `data/invoices`, then opens the results page in your browser at
`http://127.0.0.1:8765`. Only this computer can reach the page. Press Ctrl-C in the terminal when you are done.

`./run.sh path/to/folder` checks another folder. Running it again pays nothing twice. `NO_OPEN=1 ./run.sh` only
writes a read-only copy of the page to `var/dashboard.html` and exits, which is how CI runs it.

## How it works

Each invoice goes through the four stages of the brief. Every stage writes to an audit trail, and the results page
shows how far each invoice got and where it stopped.

| Stage | What happens |
|---|---|
| 1. Read | Reads the file in any of the brief's formats and pulls out the vendor, invoice number, dates, line items and totals. Letters printed where digits belong, such as `2O26`, are repaired and flagged. An optional AI reader fills only fields the rules could not read, and only with text that is printed on the invoice. |
| 2. Validate | Checks each line against the inventory database: unknown items, quantities over stock and prices that differ from the catalog. It also checks the vendor list, the math, the payment terms, the currency, fraud warning signs and duplicate copies. Each check either adds a note, holds the invoice for a named team, or rejects it. |
| 3. Approve | An invoice under $5,000 is approved automatically. From $5,000 to $25,000 needs VP sign-off, and above $25,000 needs CFO sign-off. By default that sign-off is a rule that approves only invoices that passed every check. With `--llm=live`, an AI approver and one or two AI critics review those invoices. They can approve or send to a person, never reject. |
| 4. Pay | Pays an approved invoice through the mock bank exactly once. If a run crashes or is repeated, the payment is never sent twice. A rejected invoice is logged with its reasons. |

## What it decides for the 20 sample invoices

These answers were worked out by hand from the raw files before any code ran ([hand check](docs/hand-check.md)).
The pipeline matches all 20.

| Invoice | Decision | Flags | Why |
|---|---|---|---|
| 1001 | Paid $5,000 | none | Clean. VP tier, approved. |
| 1002 | Held | quantity over stock, due before terms | 20 GadgetX billed, 5 in stock. Due the day it was issued, although the terms are Net 30. |
| 1003 | Rejected | fraud signs, out of stock, unknown vendor, unreadable date | Fraudster LLC billing $100,000 of FakeItem, a product we do not buy, "due yesterday", with pressure to wire money. |
| 1004 | Held | replaced by a revision | Passes validation, but its revision is in the same batch. Purchasing confirms which version stands before either is paid. |
| 1004 revised | Held | revised invoice | Adds 5 GadgetX to 1004. |
| 1005 | Held | quantity over stock | 8 GadgetX billed, 5 in stock. |
| 1006 | Paid $2,750 | none | Clean. Under $5,000, approved automatically. |
| 1007 | Held | quantity over stock, total does not add up, no payment terms | WidgetA 20 of 15 and WidgetB 15 of 10 in stock. The stated total is $110 less than subtotal plus tax. |
| 1008 | Rejected | unknown items, no catalog items, unknown vendor, no payment terms | SuperGizmo and MegaSprocket are not in the inventory database, and NoProd Industries is not a vendor we use. |
| 1009 | Rejected | negative quantity, negative total, no vendor, no due date, no payment terms, subtotal and total do not add up | Not a payable invoice. |
| 1010 | Held | price over catalog | A rush line bills WidgetA at $300 against the $250 catalog price. |
| 1011 (PDF) | Paid $3,000 | no payment terms (note only) | Clean. |
| 1011 (text) | Rejected | duplicate | A second copy of 1011, which was already paid. |
| 1012 (PDF) | Held | letters for digits, vendor name mismatch | "QuickShip Distributers" does not match our vendor "QuickShip Distributors". Security confirms with the vendor before paying. |
| 1012 (text) | Rejected | duplicate, letters for digits, vendor name mismatch | A second copy of 1012. |
| 1013 (JSON) | Held | quantity over stock, price differs from catalog, total does not add up | 22 WidgetA, 18 WidgetB and 9 GadgetX billed in total, all over stock. The total is $50 too high. |
| 1013 (PDF) | Rejected | duplicate, quantity over stock, price differs from catalog, total does not add up | A second copy of 1013. |
| 1014 | Held | not in US dollars | Billed in euros. Treasury converts and confirms. |
| 1015 | Paid $6,500 | no payment terms (note only) | Clean. VP tier, approved. |
| 1016 | Held | unknown item | WidgetC is not in the inventory database. The rest of the invoice is fine. |

In total, 4 are paid ($17,250), 10 are held and 6 are rejected.

## Reviewing held invoices

The results page lists every invoice in one table, with the stage where it stopped and the team that acts next. You
can filter it by outcome or team, or sort it by due date. Select a row to see that invoice beside the original file.
Use **Next** and **Previous**, or the arrow keys, to go through the list one invoice at a time.

Each held invoice has **Approve and pay** and **Reject** buttons on the same view. Both ask for a name and a reason,
which go into the audit trail. Before paying, the page shows why the invoice was held, the amount and the payee.
Paying more than $25,000, or paying an invoice held for a security reason, needs a second person's name.

## Options

```bash
python main.py --invoice_path=data/invoices/invoice_1004.json   # one invoice, with a detailed terminal view
python main.py --replay <trace_id>                              # the audit trail behind one decision
python main.py --llm=live                                       # use Gemini (GEMINI_API_KEY) or xAI (XAI_API_KEY)
```

## More detail

- [docs/hand-check.md](docs/hand-check.md): the expected answer for each sample invoice, and how it was decided.
- [docs/decision-log.md](docs/decision-log.md): each design decision and the reason for it.
- [docs/PROOF.md](docs/PROOF.md): tests, held-out invoice sets and scores, with the output of each run.

The solution was squashed into one commit for submission. Older commit hashes named in `docs/` are kept at the tag
`dev-history`.
