# Acme invoice pipeline

Acme pays its suppliers from invoices that arrive as PDF, text, JSON, CSV and XML files, many with typos, missing
data or signs of fraud ([the brief](docs/CASE.md)). This system reads each invoice, checks it against inventory and
the vendor list, and ends it in one of three states:

- **Paid** once, when every check passes.
- **Held** for a named team, with the one thing that team must check.
- **Rejected**, when the invoice should never be paid.

[![Demo: run the pipeline, open the results page, step through invoices beside the original files, and pay a held one](docs/demo/demo.gif)](docs/demo/demo.mp4)

The demo has no sound. Select it to open the full-quality video ([demo.mp4](docs/demo/demo.mp4)).

## Run it

You need Python 3.11 or newer. The first run installs into `.venv` and needs the internet once. After that, nothing
touches the network and no API key is needed.

```bash
./run.sh                      # decide every invoice in data/invoices and open the results page
./run.sh path/to/folder       # another folder, or a single file
NO_OPEN=1 ./run.sh            # write var/dashboard.html and exit, with no page to answer on
```

The results page opens at `http://127.0.0.1:8765`, which only this computer can reach. Press Ctrl-C to close it.
Running `./run.sh` again never pays an invoice twice.

The command line works too, with the `.venv` that `./run.sh` made (the brief's `invoice1.txt` is named
`invoice_1001.txt` here):

```bash
.venv/bin/python main.py --invoice_path=data/invoices/invoice_1001.txt                   # one invoice
.venv/bin/python main.py --invoice_path=data/invoices --llm=replay --state var/replay.db  # with the AI agents
.venv/bin/python main.py --replay <trace_id>                                             # one decision's audit trail
```

`--llm=replay` runs the AI approver and critics from recorded responses in `fixtures/llm/`, so the agent loop can be
seen offline with no key. `--state var/replay.db` gives it a ledger of its own, apart from the one `./run.sh` uses.
`--llm=live` calls a hosted model: Grok with `XAI_API_KEY` (after `pip install -r requirements-llm.txt`) or Gemini
with `GEMINI_API_KEY`. The recordings were made with Gemini.

## How it works

| Stage | What happens |
|---|---|
| 1. Read | Reads the file and pulls out the vendor, invoice number, dates, line items and totals. Letters printed where digits belong, such as `2O26`, are repaired and flagged. An optional AI reader fills only fields the rules could not read, and only with text printed on the invoice. |
| 2. Validate | Checks each line against the inventory database (unknown items, quantities over stock, prices that differ from the catalog), then the vendor list, the math, the terms, the currency, fraud signs and duplicates. Each check adds a note, holds the invoice for a named team, or rejects it. An invoice is held when someone at Acme can make it payable, and rejected when only a corrected invoice from the vendor can. |
| 3. Approve | Under $5,000 is approved automatically. $5,000 to $25,000 needs VP sign-off and over $25,000 needs CFO sign-off, given by a rule that approves only invoices that passed every check. With `--llm=live`, an AI approver and critics review them, and can approve or send to a person, never reject. |
| 4. Pay | Pays an approved invoice through the mock bank exactly once, even if a run crashes or is repeated. A rejected invoice is logged with its reasons. |

Every stage writes to an audit trail, and the results page shows where each invoice stopped and why.

## Answering held invoices

The results page lists every invoice with the stage where it stopped and the team that acts next. Filter by
outcome or team, or sort by due date. Select a row to see the invoice beside its original file, and use **Next**,
**Previous** or the arrow keys to step through the list.

A held invoice has **Approve and pay** and **Reject** buttons. Both ask for a name and a reason, which go into the
audit trail. Before paying, the page shows why the invoice was held, the amount and the payee. Paying more than
$25,000, or an invoice held for a security reason, needs a second person's name.

## The 20 sample invoices

[docs/hand-check.md](docs/hand-check.md) gives the expected answer for each file and the policy behind it. The
pipeline matches all 20: 4 paid ($17,250), 8 held and 8 rejected.

| Invoice | Decision | Flags | Why |
|---|---|---|---|
| 1001 | Paid $5,000 | none | Clean. VP tier, approved. |
| 1002 | Held | quantity over stock, due before terms | 20 GadgetX billed, 5 in stock. Due the day it was issued, although the terms are Net 30. |
| 1003 | Rejected | fraud signs, out of stock, unknown vendor, unreadable date | Fraudster LLC billing $100,000 of FakeItem, a product we do not buy, "due yesterday", with pressure to wire money. |
| 1004 | Held | replaced by a revision | Passes validation, but its revision is in the same batch. Purchasing confirms which version stands before either is paid. |
| 1004 revised | Held | revised invoice | Adds 5 GadgetX to 1004. |
| 1005 | Held | quantity over stock | 8 GadgetX billed, 5 in stock. |
| 1006 | Paid $2,750 | none | Clean. Under $5,000, approved automatically. |
| 1007 | Rejected | total does not add up, quantity over stock, no payment terms | The CSV total is $110 less than subtotal plus tax, so the vendor must send a corrected invoice. WidgetA 20 of 15 and WidgetB 15 of 10 in stock. |
| 1008 | Rejected | unknown items, no catalog items, unknown vendor, no payment terms | SuperGizmo and MegaSprocket are not in the inventory database, and NoProd Industries is not a vendor we use. |
| 1009 | Rejected | negative quantity, negative total, no vendor, no due date, no payment terms, subtotal and total do not add up | Not a payable invoice. |
| 1010 | Held | price over catalog | A rush line bills WidgetA at $300 against the $250 catalog price. |
| 1011 (PDF) | Paid $3,000 | no payment terms (note only) | Clean. |
| 1011 (text) | Rejected | duplicate | A second copy of 1011, which was already paid. |
| 1012 (PDF) | Held | letters for digits, vendor name mismatch | "QuickShip Distributers" does not match our vendor "QuickShip Distributors". Security confirms with the vendor before paying. |
| 1012 (text) | Rejected | duplicate, letters for digits, vendor name mismatch | A second copy of 1012. |
| 1013 (JSON) | Rejected | total does not add up, quantity over stock, price differs from catalog | The JSON total is $50 too high, so the vendor must send a corrected invoice. 22 WidgetA, 18 WidgetB and 9 GadgetX billed in total, all over stock. |
| 1013 (PDF) | Rejected | duplicate, quantity over stock, price differs from catalog, total does not add up | A second copy of 1013. |
| 1014 | Held | not in US dollars | Billed in euros. Treasury converts and confirms. |
| 1015 | Paid $6,500 | no payment terms (note only) | Clean. VP tier, approved. |
| 1016 | Held | unknown item | WidgetC is not in the inventory database. The rest of the invoice is fine. |


## Tests

```bash
pip install -r requirements-dev.txt && python -m playwright install chromium
python -m pytest tests          # unit and integration tests
python -m pytest e2e            # fresh clone, ./run.sh and the results page in Chromium
python -m eval.guards           # every invoice set, LLM replay, money and chaos checks
```

CI runs all of these offline on every push (`.github/workflows/ci.yml`).
