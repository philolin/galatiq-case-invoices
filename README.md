# Acme invoice pipeline

The [case brief](docs/CASE.md) says Acme loses $2M a year to manual invoice processing. This system reads each invoice, checks it against inventory and the vendor list, and ends it in one of three states:

- **Paid**: every check passed and the money was sent once. Running the same files again sends nothing new ([second-run output](docs/evidence/second-run.txt)).
- **Held for review**: nothing was paid, and a named team has a specific step to take.
- **Rejected**: it should not be paid as sent.

Every invoice on the results page shows its decision, the reason, the next step, and which team takes it. It also shows how far the invoice got through the five steps (read, extract, validate, approve, pay), which step stopped it, and why.

Each claim below links to the saved output of the command that backs it. `scripts/evidence.sh` reruns every one of those commands and rewrites [`docs/evidence/`](docs/evidence/); each file starts with its command and the commit it ran on.

## Run it

```bash
./run.sh                    # every invoice in data/invoices
./run.sh path/to/folder     # another folder
```

The first run creates `.venv` and installs three packages from `requirements.txt`. Then it checks every invoice and opens the results page. `run.sh` refuses Python older than 3.11. The run needs no API key, and after the install it needs no network: [a fresh clone run with no network route and pip limited to a local wheel folder](docs/evidence/offline-run.txt).

The ledger in `var/ap_state.db` keeps every decision, so a second `./run.sh` over the same files redoes nothing and pays nothing ([output](docs/evidence/second-run.txt)). Before this change a second run sent 5 new transfers ([output at the old commit](docs/evidence/second-run-before-fix.txt)). A file keeps its first decision while its name and bytes are unchanged, even if you change settings such as `--llm`; delete `var/` to decide everything again. The results page shows the files of the latest run only.

![Results page](docs/img/dashboard_top.png)

The top of the page lists every invoice with its five steps. A check means the step is done, a cross marks the step that stopped the invoice, and an empty circle means the invoice never reached that step. The last two columns give the reason in a few words and the team that acts next. Each row links to that invoice's card ([whole table](docs/img/dashboard_queue.png)). Each card repeats the five steps, with a short note under each one: a [paid card](docs/img/dashboard_paid_card.png), a [rejected card](docs/img/dashboard_rejected_card.png), and the held card below.

A held invoice with its details open. The details show what was read from the file, every check that raised something, the approval, and the audit trail:

![A held invoice](docs/img/dashboard_held_card.png)

## What it decides on the 20 sample invoices

Before changing any code, I read all 20 files by hand and wrote down the expected fields, decision and reason in [docs/hand-check.md](docs/hand-check.md). That is the gold file, `eval/gold.json`.

| Decision | Invoices |
|---|---|
| Paid, $17,250 in total | 1001, 1006, 1011 (PDF), 1015 |
| Held for review | 1002, 1004 and its revision, 1005, 1007, 1010, 1012 (PDF), 1013 (JSON), 1014, 1016 |
| Rejected | 1003, 1008, 1009, and the second copies of 1011, 1012 and 1013 |

The pipeline matches all 20, with 0 wrong payments: [score output](docs/evidence/dev-score.txt).

## The policy

One table, `SEVERITY` in [`invoice_agents/domain.py`](invoice_agents/domain.py), maps each of the 31 checks to "note", "needs a person" (held) or "stops payment" (rejected). `OWNER` in the same file names the team that acts on each. [`e2e/cases.py`](e2e/cases.py) holds one end-to-end case per check, and [the e2e output](docs/evidence/e2e.txt) shows each check's invoice getting the expected decision on the page.

- **Held** when a person can fix or confirm something: more units billed than we stock, an unknown item, a price more than 10% over catalog, a foreign currency, a due date earlier than the terms allow, letters printed where digits belong (such as `2O26`), an unknown vendor, a vendor name that does not exactly match the vendor list, fraud warning signs, a revision of an invoice already handled, an original whose revision is in the same batch (the batch is grouped by vendor and invoice number before anything is decided), or the same goods and total under a new invoice number.
- **Rejected** when there is nothing to fix: a negative quantity or total, no product we buy, a product listed with no price, or an exact copy of an invoice already handled.
- **Paid** only when nothing is held or rejected.

**Approval tiers.** An invoice under $5,000 is approved automatically. From $5,000 to $25,000 the policy calls for VP sign-off, and over $25,000 for CFO sign-off. In the default run that sign-off is a rule: it approves any invoice that passed every check, and no person reviews it. The results page says so on each such invoice. With `--llm=live`, an AI approver and one critic (VP tier) or two critics (CFO tier) stand in for the sign-off; that path is shown in `tests/test_llm.py` with scripted model replies and in [a replay of recorded Gemini responses](docs/evidence/llm-replay.txt).

## Proof

| What | Result | Output |
|---|---|---|
| Verify scorecard: fresh clone, `./run.sh` twice offline, every card checked in Chromium against the hand check | dev 20/20, flags 20/20, 0 wrong payments, 0 duplicate payments, 0 crashed files, 20/20 cards | [before the pipeline view](docs/evidence/verify-before.txt), [after](docs/evidence/verify-after.txt), [latest](docs/evidence/verify.txt), [history](docs/evidence/verify-scores.tsv) |
| The scorecard catches a planted mistake | stock shortfall made a note and the step map broken: dev 19/20, 1 wrong payment, 15 cards fail; reverted: all clean | [planted](docs/evidence/verify-planted.txt), [reverted](docs/evidence/verify-reverted.txt) |
| Sample invoices vs. hand-checked gold | 20/20 decisions, 0 wrong payments | [dev-score.txt](docs/evidence/dev-score.txt) |
| Held-out set (59 generated invoices, seed 31337; blind when first scored at 54/59) | 55/59 decisions, 0 wrong payments | [heldout-score.txt](docs/evidence/heldout-score.txt) |
| End to end: `./run.sh` on a fresh clone, page checked in Chromium, one test per outcome, per check, and per edge case | see file | [e2e.txt](docs/evidence/e2e.txt) |
| Unit and integration tests | see file | [unit-tests.txt](docs/evidence/unit-tests.txt) |
| Every decision re-derived from its audit trail | 20/20 reproduced | [replay-all.txt](docs/evidence/replay-all.txt) |
| Second `./run.sh` on the same files | same 4 bank transfers before and after | [second-run.txt](docs/evidence/second-run.txt) |

The scorecard is a project skill, [`.claude/skills/verify/`](.claude/skills/verify/SKILL.md). Run `python .claude/skills/verify/scorecard.py --note "what changed"`. It clones the working tree, runs `./run.sh` twice with no network route, and reads the money from the mock bank's table. It then opens the results page in Chromium and compares every card with [docs/hand-check.md](docs/hand-check.md). Each problem it reports names the file, the check, the expected and actual values, and a screenshot or log. Each run adds a row to [verify-scores.tsv](docs/evidence/verify-scores.tsv) and says which numbers got better or worse since the previous row.

A payment counts as wrong if it pays an invoice the gold does not pay, or pays the wrong amount. The 4 held-out misses are all held instead of decided: h02 and h04 should have been paid, and h46 and h47 should have been rejected (lines starting `decision expected` in [heldout-score.txt](docs/evidence/heldout-score.txt)).

The e2e cases include a duplicate copy, a negative quantity, an unknown vendor, a euro invoice, an early due date, an empty file, a binary file, a truncated PDF, an empty input folder, and a second run over the same folder. One check, `LOW_CONFIDENCE`, cannot fire in `./run.sh`: it needs the optional LLM to read a field differently from the rules parser. `tests/test_llm.py::test_parser_and_llm_disagreeing_on_a_key_field_holds_the_invoice` covers it instead.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) installs the test tools and a local wheel folder with network, then runs the e2e suite, the tests, both scores, the replay and a pay-twice check inside a network namespace with no route out.

## The LLM is optional

The default run makes no LLM call (the run log says `LLM: off`, [output](docs/evidence/offline-run.txt)). To turn it on, set `GEMINI_API_KEY` and pass `--llm=live` to `main.py`. For xAI, set `XAI_API_KEY` and run `pip install -r requirements-llm.txt` first. `--llm=replay` uses the 36 recorded Gemini responses in `fixtures/llm/` with no network, and still matches the gold on all 20 sample invoices ([output](docs/evidence/llm-replay.txt)). The approver is called only for an invoice that no check held or rejected: `tests/test_money_safety.py::test_stock_shortfall_is_held_and_never_paid_even_on_rerun` asserts that only the policy gate decides a held invoice.

## More commands

```bash
python main.py --invoice_path=data/invoices/invoice_1004.json   # one invoice, with a detailed terminal card
python main.py --replay <trace_id>                              # audit trail and re-derivation of one decision
python main.py --queue                                          # what is waiting for a person
python dashboard.py                                             # rewrite var/dashboard.html from the ledger
python -m eval.mutate --seed 7 --layouts std,alt,alt2 --out /tmp/heldout   # generate another held-out set
```

Each was run once by `scripts/evidence.sh`: [output](docs/evidence/more-commands.txt).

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
    T -- VP / CFO --> A[Sign-off rule,<br/>or LLM + critic]
    A --> P
    P --> LD[(Ledger and<br/>append-only audit trail)]
    RJ --> LD
    H --> LD
    LD --> D[Results page]
```

## Decisions and history

[docs/decision-log.md](docs/decision-log.md) records each decision with its reason and evidence, including where my hand check overruled the earlier gold file.

## Layout

```
run.sh                  one command: install, run, open the results page
main.py                 CLI (--invoice_path, --replay, --queue, --llm)
dashboard.py            writes the static results page
seed_inventory.py       inventory with catalog prices, vendor list
invoice_agents/
  domain.py             types, the policy table, owners, tiers
  ingest.py             file -> Invoice (JSON/CSV/XML/text/PDF)
  normalize.py          dates, money, scan-error repairs, SKUs, invoice numbers
  validation.py         every check, each with a plain message and next step
  orchestrator.py       one invoice end to end; builds the reason and next steps
  progress.py           the five steps and the one that stopped an invoice, for the results page
  agents.py, llm.py     optional LLM extraction, approver and critic
  payment.py            idempotent payment and mock bank
  store.py              SQLite reference data and ledger
  render.py             terminal output and replay
eval/                   gold.json, score.py, mutate.py, heldout/, results/
e2e/                    fresh-clone end-to-end cases
scripts/evidence.sh     reruns every quoted command into docs/evidence/
.claude/skills/verify/  the verify scorecard and its feature map
docs/                   hand check, decision log, case brief, evidence, screenshots
```
