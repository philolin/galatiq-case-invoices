# Acme invoice pipeline

The [case brief](docs/CASE.md) says Acme loses $2M a year to manual invoice processing. This system reads each invoice, checks it against inventory and the vendor list, and ends it in one of three states. **Paid** means every check passed and the money was sent once. **Held** means nothing was paid and a named team has one specific step to take. **Rejected** means it should not be paid as sent. Every link below opens the saved output of the command that proves the claim; `scripts/evidence.sh` reruns them all.

## Scorecard

| Criterion | What we claim | Proof |
|---|---|---|
| **Functionality** | One command decides every file. On the 20 sample invoices it matches the hand-checked answers 20 of 20. On 118 new invoices it had never seen, built to hit every trap we could name, the first and only blind score was 106 of 118, and every miss was a hold, never a payment. | [dev score](docs/evidence/dev-score.txt) · [blind held-out score](docs/evidence/heldout2-first-score.txt) · [fresh clone, no network](docs/evidence/offline-run.txt) |
| **Code quality** | One table holds the whole policy (`domain.SEVERITY`); every layout goes through one reader; money is `Decimal` everywhere. 183 unit and integration tests plus 92 browser tests on a fresh clone. | [unit tests](docs/evidence/unit-tests.txt) · [e2e](docs/evidence/e2e.txt) |
| **Agentic sophistication** | Reader, validator, approver with one or two critics, and payment agents, each writing an append-only audit trail. The optional LLM only fills gaps: any value it returns that is not printed on the invoice is thrown out and the invoice held. Text inside an invoice that tells the system to approve is held for Security. | [recorded Gemini run](docs/evidence/llm-replay.txt) · [every decision replayed from its trail](docs/evidence/replay-all.txt) · `tests/test_runtime.py` |
| **Shipping mindset** | Runs offline with no API key. Bank failures, lost bank answers and a process killed mid-payment never pay twice: the chaos run proves it across 50 random fault patterns. It and an independent review found five ways an order could be paid twice; each is fixed and has a test. Running the same folder twice sends nothing new. | [chaos run](docs/evidence/chaos.txt) · [payment ledger after two runs](docs/evidence/ledger.txt) · [CI](.github/workflows/ci.yml) |
| **Presentation** | Every number here links to its raw output; [the decision log](docs/decision-log.md) records each judgment call and who made it. | this table |
| **Above and beyond** | 51 traps from the brief and beyond (look-alike letters in a vendor name, a renumbered copy, an order split to stay under an approval limit, a scanned PDF, two invoices in one file) in 24 layouts, each with a test. | [`eval/traps.py`](eval/traps.py) · [hand-written gold](eval/heldout2/gold.json) · [score](docs/evidence/heldout2-score.txt) |
| **UI/UX** | A results page a non-technical reader can act on: each card says the decision, why in plain words, what happens next, and which team does it, and shows how far the invoice got through the five steps (read, extract, validate, approve, pay), which step stopped it, and why. | [paid](docs/img/dashboard_paid_card.png) · [held](docs/img/dashboard_held_card.png) · [rejected](docs/img/dashboard_rejected_card.png) |

**Business impact, measured.** Across the 20 samples and the 118 held-out invoices, the system sent 86 payments worth $241,033.20 and paid nothing it should not have: 0 wrong payments, a 0% payment error rate. It kept $59,683.43 of held-out invoices from being paid until a person checks them (fraud signs, look-alike vendors, a changed payee, unreadable scans). It decided 88 of the 118 held-out invoices with no person involved and gave each of the other 30 one named step. It reads and decides 118 invoices in about 1.2 seconds.

**Business impact, estimated.** The data has no handling times. If a clerk spends 10 minutes per invoice (an assumption), the 88 invoices decided without a person are about 15 hours of work per 118 invoices.

**What it does not claim.** The repo has no bank details, receipts or purchase orders, so no check uses them. The second held-out score (118 of 118) came after fixing what the first one found, so it is no longer blind. With no LLM, the VP and CFO "sign-off" is a rule that approves any invoice that passed every check; no person reviews it.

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

One table, `SEVERITY` in [`invoice_agents/domain.py`](invoice_agents/domain.py), maps each of the 43 checks to "note", "needs a person" (held) or "stops payment" (rejected). `OWNER` in the same file names the team that acts on each. [`e2e/cases.py`](e2e/cases.py) holds one end-to-end case per check, and [the e2e output](docs/evidence/e2e.txt) shows each check's invoice getting the expected decision on the page.

- **Held** when a person can fix or confirm something: more units billed than we stock, an unknown item, a price more than 10% over catalog, a foreign currency, a due date earlier than the terms allow, letters printed where digits belong (such as `2O26`), an invoice dated in the future, an unknown vendor, a vendor name that does not exactly match the vendor list (look-alike letters included), fraud warning signs, a payee other than the vendor, text telling the system to approve, a credit memo, an amount in words that disagrees with the digits, a revision of an invoice already handled, an original whose revision is in the same batch (the batch is grouped by vendor and invoice number before anything is decided), the same goods and total under a new invoice number, a second invoice from one vendor in a week just under an approval limit, an unreadable file, or a bank that has not confirmed a payment (the next run retries it).
- **Rejected** when there is nothing to fix: a negative quantity or total, no product we buy, a product listed with no price, or an exact copy of an invoice already handled.
- **Paid** only when nothing is held or rejected.

**Approval tiers.** An invoice under $5,000 is approved automatically. From $5,000 to $25,000 the policy calls for VP sign-off, and over $25,000 for CFO sign-off. In the default run that sign-off is a rule: it approves any invoice that passed every check, and no person reviews it. The results page says so on each such invoice. With `--llm=live`, an AI approver and one critic (VP tier) or two critics (CFO tier) stand in for the sign-off; that path is shown in `tests/test_llm.py` with scripted model replies and in [a replay of recorded Gemini responses](docs/evidence/llm-replay.txt).

## Proof

| What | Result | Output |
|---|---|---|
| Verify scorecard: fresh clone, `./run.sh` twice offline, every card checked in Chromium against the hand check | dev 20/20, flags 20/20, 0 wrong payments, 0 duplicate payments, 0 crashed files, 20/20 cards | [before the pipeline view](docs/evidence/verify-before.txt), [after](docs/evidence/verify-after.txt), [latest](docs/evidence/verify.txt), [history](docs/evidence/verify-scores.tsv) |
| The scorecard catches a planted mistake | stock shortfall made a note and the step map broken: dev 19/20, 1 wrong payment, 15 cards fail; reverted: all clean | [planted](docs/evidence/verify-planted.txt), [reverted](docs/evidence/verify-reverted.txt) |
| Sample invoices vs. hand-checked gold | 20/20 decisions, 0 wrong payments | [dev-score.txt](docs/evidence/dev-score.txt) |
| Held-out traps (118 invoices, seed 4721), first and only blind score | 106/118 decisions, 0 wrong payments | [heldout2-first-score.txt](docs/evidence/heldout2-first-score.txt) |
| Same set after fixing the general causes (no longer blind) | 118/118, 0 wrong payments | [heldout2-score.txt](docs/evidence/heldout2-score.txt) |
| Earlier held-out set (seed 31337, used up: it shaped earlier rules) | 59/59 now, 54/59 when it was blind | [heldout-score.txt](docs/evidence/heldout-score.txt) |
| Bank faults and a killed run, rerun until decided | every money invariant held | [chaos.txt](docs/evidence/chaos.txt) |
| Payment ledger after `./run.sh` twice | 4 payments, 4 bank transfers, $17,250 | [ledger.txt](docs/evidence/ledger.txt) |
| End to end: `./run.sh` on a fresh clone, page checked in Chromium, one test per outcome, per check, and per edge case | see file | [e2e.txt](docs/evidence/e2e.txt) |
| Unit and integration tests | see file | [unit-tests.txt](docs/evidence/unit-tests.txt) |
| Every decision re-derived from its audit trail | 20/20 reproduced | [replay-all.txt](docs/evidence/replay-all.txt) |
| Second `./run.sh` on the same files | same 4 bank transfers before and after | [second-run.txt](docs/evidence/second-run.txt) |

The scorecard is a project skill, [`.claude/skills/verify/`](.claude/skills/verify/SKILL.md). Run `python .claude/skills/verify/scorecard.py --note "what changed"`. It clones the working tree, runs `./run.sh` twice with no network route, and reads the money from the mock bank's table. It then opens the results page in Chromium and compares every card with [docs/hand-check.md](docs/hand-check.md). Each problem it reports names the file, the check, the expected and actual values, and a screenshot or log. Each run adds a row to [verify-scores.tsv](docs/evidence/verify-scores.tsv) and says which numbers got better or worse since the previous row.

A payment counts as wrong if it pays an invoice the gold does not pay, or pays the wrong amount. The 12 blind misses on seed 4721 were all holds on three layouts kept out of development (an indented key/value export, an HTML page, a boxed two-column layout); [the decision log](docs/decision-log.md#20-every-trap-a-fresh-held-out-seed-and-an-unattended-run-2026-12-17) lists the general cause behind each and how it was fixed. I wrote that gold by hand from the raw files before the first score; afterwards it agreed with the generator's own answers on every invoice.

The e2e cases include a duplicate copy, a negative quantity, an unknown vendor, a euro invoice, an early due date, an empty file, a binary file, a truncated PDF, an empty input folder, and a second run over the same folder. One check, `LOW_CONFIDENCE`, cannot fire in `./run.sh`: it needs the optional LLM to read a field differently from the rules parser. `tests/test_llm.py::test_parser_and_llm_disagreeing_on_a_key_field_holds_the_invoice` covers it instead.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) installs the test tools and a local wheel folder with network, then runs the e2e suite, the tests, all three scores, two chaos runs, the replay and a pay-twice check inside a network namespace with no route out.

## The LLM is optional

The default run makes no LLM call (the run log says `LLM: off`, [output](docs/evidence/offline-run.txt)). To turn it on, set `GEMINI_API_KEY` and pass `--llm=live` to `main.py`. For xAI, set `XAI_API_KEY` and run `pip install -r requirements-llm.txt` first. `--llm=replay` uses the 36 recorded Gemini responses in `fixtures/llm/` with no network, and still matches the gold on all 20 sample invoices ([output](docs/evidence/llm-replay.txt)). The approver is called only for an invoice that no check held or rejected: `tests/test_money_safety.py::test_stock_shortfall_is_held_and_never_paid_even_on_rerun` asserts that only the policy gate decides a held invoice.

## More commands

```bash
python main.py --invoice_path=data/invoices/invoice_1004.json   # one invoice, with a detailed terminal card
python main.py --replay <trace_id>                              # audit trail and re-derivation of one decision
python main.py --queue                                          # what is waiting for a person
python dashboard.py                                             # rewrite var/dashboard.html from the ledger
python -m eval.mutate --seed 7 --layouts std,alt,alt2 --out /tmp/heldout   # generate another held-out set
python -m eval.chaos --invoices data/invoices                  # bank faults and a killed run, rerun until decided, check no double pay
python -m eval.traps --seed 8 --out /tmp/traps                  # every trap in two or more layouts, with the expected decisions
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
eval/                   gold.json, score.py, traps.py, mutate.py, chaos.py, heldout/, heldout2/
e2e/                    fresh-clone end-to-end cases
scripts/evidence.sh     reruns every quoted command into docs/evidence/
.claude/skills/verify/  the verify scorecard and its feature map
docs/                   hand check, decision log, case brief, evidence, screenshots
```
