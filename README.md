# Acme invoice pipeline

Acme loses **$2M a year** to manual invoice processing, with a 30% error rate and 5-day delays. This system reads each invoice, checks it against inventory and the vendor list, and decides one of three things. **Paid** means every check passed and the money was sent, exactly once. **Held for review** means nothing was paid and a person has one specific step to take. **Rejected** means it should never be paid as sent. Every decision comes with the reason in plain English and the next step.

## Run it

```bash
./run.sh
```

That one command sets up the Python packages in `.venv` (first time only), checks every invoice in `data/invoices`, and opens the results page in your browser. It needs Python 3.11 or newer. It needs no API key, and after the first install it never touches the network.

![Results page](docs/img/dashboard_top.png)

Every card says why and what to do next. "Show details" opens what was read from the invoice, every check, the approval, and the audit trail:

![A rejected invoice](docs/img/dashboard_rejected_card.png)

## What it decides on the 20 sample invoices

Before changing any code, I read all 20 files by hand and wrote down the expected fields, decision and reason: [docs/hand-check.md](docs/hand-check.md). That is the gold standard (`eval/gold.json`).

| Decision | Invoices |
|---|---|
| Paid, $19,140 in total | 1001, 1004, 1006, 1011 (PDF), 1015 |
| Held for review | 1002, 1004 revision, 1005, 1007, 1010, 1012 (PDF), 1013 (JSON), 1014, 1016 |
| Rejected | 1003 (fraud), 1008 (products we do not buy), 1009 (negative quantities), and the second copies of 1011, 1012 and 1013 |

The policy behind these:

- **Held** when a person can fix or confirm something. Examples: more units billed than we stock, an unknown item from an approved vendor, a price above catalog, a foreign currency, an early due date, an unknown vendor, a vendor name that does not exactly match our vendor list (1012 says it is "QuickShip Distributers, formerly FastShip Ltd."; an invoice cannot confirm its own name change), fraud warning signs, a revision of an invoice already paid, or the same goods and total under a new invoice number.
- **Rejected** when there is nothing to fix. Examples: negative quantities or totals, no product we buy, a product marked as not real, or an exact second copy of an invoice already handled.
- **Paid** only when nothing is flagged. Under $5,000 is approved automatically. From $5,000 to $25,000 a simulated VP review approves it, and over $25,000 a simulated CFO review with a second critique.

## Proof

```bash
python -m eval.score --strict                                                        # sample invoices vs. hand-checked gold
python -m eval.score --gold eval/heldout/gold.json --invoices eval/heldout/invoices  # blind held-out set
python -m pytest -q                                                                  # unit and integration tests
python -m pytest e2e -s                                                              # ./run.sh on a fresh clone, checked in a browser
```

| Set | Decisions matching gold | Wrong payments |
|---|---|---|
| Sample invoices (`data/invoices`, 20) | **20/20** | **0** |
| Blind held-out (`eval/heldout`, seed 31337, 59 generated cases, scored once after the pipeline was frozen) | 54/59 | **0** |

The score script counts a payment as wrong if it pays an invoice the gold does not pay, or pays the wrong amount. All 5 held-out misses are invoices **held** instead of paid or rejected. They come in layouts the rules-based reader cannot parse (pipe-delimited text, camelCase JSON, an email body, a dot-leader tax line), so a person sees them. The full output is in [`eval/results/`](eval/results/).

CI (`.github/workflows/ci.yml`) runs every step inside a Linux network namespace with no route out. The e2e test clones the repository, runs `./run.sh` with no API key and with pip limited to a local wheel folder, opens the page in Chromium, and checks that all 20 invoices show the expected decision, a reason and a next step. CI also replays every decision from the audit trail, and it runs INV-1004 twice plus its revision to confirm exactly one bank transfer.

## The LLM is optional

Rules alone decide every sample invoice correctly, so the default run makes **no LLM call**. An LLM would help with layouts the rules cannot read, like the held-out misses above. It can also act as the VP or CFO approver, with a critic that can change the decision. To turn it on, set `GEMINI_API_KEY` and pass `--llm=live` to `main.py`. For xAI, set `XAI_API_KEY` and run `pip install -r requirements-llm.txt` first. `--llm=replay` uses the 36 Gemini responses recorded in `fixtures/llm/` with no network. The LLM cannot change an amount or approve anything a check flagged; it only sees invoices the rules have already cleared.

## More commands

```bash
python main.py --invoice_path=data/invoices/invoice_1004.json   # one invoice, with a detailed terminal card
python main.py --replay <trace_id>                              # audit trail and re-derivation of one decision
python main.py --queue                                          # what is waiting for a person
python dashboard.py                                             # rewrite var/dashboard.html from the ledger
python -m eval.mutate --seed 7 --layouts std,alt,alt2 --out /tmp/heldout   # generate another held-out set
```

The ledger in `var/ap_state.db` persists between runs, so running an invoice a second time is caught as a duplicate. `./run.sh` always starts from an empty ledger.

## How it works

```mermaid
flowchart LR
    F[invoice file<br/>pdf txt json csv xml] --> I[Read<br/>format parsers, pypdf]
    I -. optional .-> L[LLM extraction<br/>fills gaps only]
    I --> V[Checks<br/>inventory, vendor list, math,<br/>terms, fraud signs, duplicates]
    L -.-> V
    V --> G{Policy table<br/>domain.SEVERITY}
    G -- stops payment --> RJ[Rejected]
    G -- needs a person --> H[Held for review]
    G -- nothing flagged --> T{Amount}
    T -- under $5K --> P[Pay once<br/>idempotency key]
    T -- VP / CFO --> A[Simulated approver<br/>rules, or LLM + critic]
    A --> P
    P --> LD[(Ledger and<br/>append-only audit trail)]
    RJ --> LD
    H --> LD
    LD --> D[Results page]
```

Each check produces a flag with a plain-English message and the action a reviewer takes. One table in `invoice_agents/domain.py` maps each flag to "note", "needs a person" or "stops payment", and the outcome follows from it. The held-out generator labels its cases with the same table, so the policy is written down in one place.

## Decisions and history

[docs/decision-log.md](docs/decision-log.md) records each decision with its reason and evidence. That includes where my hand check overruled the earlier gold file, and why.

## Layout

```
run.sh                  one command: install, run, open the results page
main.py                 CLI (--invoice_path, --replay, --queue, --llm)
dashboard.py            writes the static results page
seed_inventory.py       inventory with catalog prices, vendor list
invoice_agents/
  domain.py             types, the policy table, tiers
  ingest.py             file -> Invoice (JSON/CSV/XML/text/PDF)
  normalize.py          dates, money, scan-error repairs, SKUs, invoice numbers
  validation.py         every check, each with a plain message and next step
  orchestrator.py       one invoice end to end; builds the reason and next steps
  agents.py, llm.py     optional LLM extraction, approver and critic
  payment.py            idempotent payment and mock bank
  store.py              SQLite reference data and ledger
  render.py             terminal output and replay
eval/                   gold.json, score.py, mutate.py, heldout/, results/
e2e/                    fresh-clone end-to-end test
docs/                   hand check, decision log, case brief, screenshots
```
