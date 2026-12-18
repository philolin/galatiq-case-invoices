# Acme invoice pipeline

Acme loses about $2M a year to manual invoice processing, with a 30% error rate and 5-day delays ([brief](docs/CASE.md)).
This system reads each invoice in any of the formats in the brief, checks it against inventory and the vendor list,
and ends it in one of three states: **paid** once, **held** for a named team with one specific step, or **rejected**.
On the 20 sample invoices it matches a hand check 20 of 20 and pays nothing it should not. A clerk still answers the
held ones, on a review page that pays or rejects each with their name and a note. One command runs it (needs Python 3.11 or newer; the first run installs into `.venv` and needs the internet once, for pip):

```bash
./run.sh          # install on first run, decide every invoice in data/invoices, open the results page
./review.sh       # a page on this computer where a person approves and pays, or rejects, each held invoice
```

![Results page](docs/img/dashboard_top.png)

## What it means for the business

| The brief's problem | What this system does | Measured on |
|---|---|---|
| 30% error rate | 0 wrong payments today on every set: no invoice paid that the answers do not pay, no wrong amount. A fresh trap seed scored once found one (a changed payee in a JSON field the reader skipped); it is fixed and guarded | [PROOF.md](docs/PROOF.md): 20 samples, 36 realistic invoices written by someone who never saw the code, 28 attack invoices written by a grader, 413 generated invoices |
| Manual handling of every invoice | 10 of the 20 samples are decided with no person (4 paid, 6 rejected); each of the other 10 names the team and the one step it takes | [dev score](docs/evidence/dev-score.txt) |
| 5-day delays | the 20 samples are read, checked and paid in about half a second (median of 5 runs of `main.py` on a fresh ledger, on the build container); a held invoice is answered on the review page in one click once the team has checked it | [timing](docs/evidence/timing.txt) |
| Fraud and double payments | look-alike vendors, a changed payee, text telling the system to approve, copies and renumbered copies are held or rejected; bank faults and a killed run never pay twice | [chaos run](docs/evidence/chaos.txt), [traps](eval/traps.py) |

**What it does not claim.** The samples are small, and the brief gives no handling times, so no dollar saving is
measured. As a labelled assumption only: if the brief's $2M a year scales with the invoices a person handles, then
deciding 10 of the 20 samples with no person would remove about half of that handling, roughly $1M a year, and the
held half still needs a person but arrives with the problem and the team named. Invoices in layouts the rules reader has not seen are read less well. On 24 realistic invoices written by
someone who never saw the code and scored once before anyone tuned for them, it decided 13 correctly with rules only
and 15 with Gemini filling gaps, with no wrong payment either way. Today those numbers are 13 and 17: the misses are
payable invoices held for a person (9 and 6) and should-reject invoices held instead (2 and 1)
([scores](docs/PROOF.md#results-by-invoice-set)). With no LLM, the VP and CFO sign-off is a rule that approves an
invoice that passed every check; no person reviews it, and each such card says so. Text that tells the system to
approve or skip review is caught by phrase patterns, so new wording can get past them; with an LLM on, the approver
and critics also read the document and are told to hold on such text. The repo has no bank details, receipts or
purchase orders, so no check uses them.

## Scorecard

Graded blind against the brief's seven criteria by reviewers who did not write the code
([before](docs/evidence/grade-before.md), [after](docs/evidence/grade-after.md)).

| Criterion | Before | After | What still blocks a 5 |
|---|---|---|---|
| Functionality | 3 | 4 | New wordings of "do not pay" can pass the rules under $5,000; graders' wrong payments fell 12, 9, 2, all fixed |
| Code quality | 3 | 4 | The graded commit failed one guard, since resolved by the owner; validation.py is long |
| Agentic sophistication | 2 | 4 | The default run is offline by the owner's choice, so no agent reads clean invoices under $5,000 |
| Shipping mindset | 4 | 4 | Wide eval surface, kept because it guards money |
| Presentation | 3 | 4 | Dense; no measured dollar saving (the brief gives no handling cost) |
| Above/Beyond | 4 | 5 | |
| UI/UX | 3 | 4 | Two names are typed, not two logins |

The last blind grade's own gaps were fixed after it; [grade-after.md](docs/evidence/grade-after.md) lists each with
its evidence.

## How a decision is made

```mermaid
flowchart LR
    F[invoice file<br/>pdf txt json csv xml html] --> I[Read<br/>rules reader]
    I -- a field is missing --> L[LLM reader<br/>fills only the gaps,<br/>only with text printed on the invoice]
    I --> V[Checks<br/>inventory, vendor list, math,<br/>terms, fraud signs, duplicates]
    L --> V
    V --> G{Policy table<br/>domain.SEVERITY}
    G -- stops payment --> RJ[Rejected]
    G -- needs a person --> H[Held: named team,<br/>one step]
    G -- nothing flagged --> T{Amount}
    T -- under $5K --> P[Pay once<br/>idempotency key]
    T -- VP / CFO tier --> A[Sign-off rule, or LLM approver<br/>+ 1 or 2 critics]
    A -- approves --> P
    A -- objects --> H
    H --> R[Review page:<br/>a person pays or rejects]
    R --> P
    P --> LD[(Ledger and<br/>append-only audit trail)]
    RJ --> LD
    LD --> D[Results page]
```

The agents run in a plain Python state machine, [`orchestrator.py`](invoice_agents/orchestrator.py), not LangGraph: the flow has one branch and one bounded loop, and LangGraph added 40 dependencies to an offline install ([decision log](docs/decision-log.md#2-orchestration-a-plain-state-machine-not-langgraph)).

1. **Read.** One reader handles every format and layout in the samples and the common real-world ones (emails,
   remit-to blocks, accounting exports, portal JSON, HTML tables).
2. **Fill gaps with an LLM, only when needed.** If the rules reader leaves a needed field empty, the LLM reads the
   document. A value it returns that is not printed on the invoice is thrown out and the invoice held. A complete
   reading costs no call. With no key the invoice is held and says what is missing.
3. **Check.** 47 checks, each mapped in one table to "note", "needs a person" or "stops payment", and each with the
   team that acts on it.
4. **Approve.** Under $5,000 is approved automatically. With `--llm=live`, an approver agent with tools (inventory,
   vendor list, vendor history) reviews each VP or CFO tier invoice that no check flagged. It and one or two critic
   agents read the document itself, not only the extracted fields, and the approver reconsiders on disagreement.
   An objection, no agreement, a failed call or a missing recording sends the invoice to a person. Only the rules
   reject.
5. **Pay once.** One idempotency key per vendor and invoice number. Each run first settles any payment the bank has not
   confirmed, so a crash, a lost bank answer, a rerun or a double click never pays twice.
6. **Suggest, never decide, on held invoices.** With an LLM on, an advisor agent reads each held invoice and suggests
   pay, reject or keep holding, quoting the document or the lookups. The card shows it as a suggestion, not a person's
   review, and the invoice stays held until a person answers. Code refuses a "pay" suggestion unless every finding is
   shown to be a misreading. On 54 held invoices it agrees with the expected answer 50 times (always "keep holding"
   would agree 48 times) and never suggests paying one a person must not pay ([output](docs/evidence/advisor.txt)).

## Answering held invoices

`./review.sh` serves the results page on `http://127.0.0.1:8765` with **Approve and pay** and **Reject** on each held
invoice. Both need a name and a note, and paying shows the amount and payee first. The answer goes to the audit trail
and pays through the same idempotent payment as the pipeline. Paying one version of a revised invoice closes the other
version without paying it. Paying an invoice over $25,000, or one held for a Security-owned reason (fraud signs, prompt injection, look-alike vendor, payee mismatch), needs two different names (`--second <name>`, or the second-approver field on the page); rejecting needs one. The page has no logins, so it records the names typed, not who typed them. The same is available as `python main.py --resolve <file> --pay|--reject --by <name> --note <why>`.

| Held invoice | Confirm before paying | After |
|---|---|---|
| ![held](docs/img/review_held_before.png) | ![confirm](docs/img/review_confirm.png) | ![after](docs/img/review_held_after.png) |

The results page filters by outcome and team, sorts by due date, and works on a phone. Each card says the decision,
why in plain words, the due date, and the next step and team; codes and the audit trail sit in a collapsed "Technical
details" block. Cards: [paid](docs/img/dashboard_paid_card.png), [held](docs/img/dashboard_held_card.png),
[rejected](docs/img/dashboard_rejected_card.png).

## What it decides on the 20 sample invoices

Before writing any code I read all 20 files by hand and wrote down the expected fields, decision, reason and flags in
[docs/hand-check.md](docs/hand-check.md).

| Decision | Invoices |
|---|---|
| Paid, $17,250 in total | 1001, 1006, 1011 (PDF), 1015 |
| Held for review | 1002, 1004 and its revision, 1005, 1007, 1010, 1012 (PDF), 1013 (JSON), 1014, 1016 |
| Rejected | 1003, 1008, 1009, and the second copies of 1011, 1012 and 1013 |

## The policy

One table, `SEVERITY` in [`invoice_agents/domain.py`](invoice_agents/domain.py), maps each of the 47 checks to "note", "needs a person" (held) or "stops payment" (rejected). `OWNER` in the same file names the team that acts on each. [`e2e/cases.py`](e2e/cases.py) holds one end-to-end case per check, and [the e2e output](docs/evidence/e2e.txt) shows each check's invoice getting the expected decision on the page.

- **Held** when a person can fix or confirm something: more units billed than we stock, an unknown item, a unit price that differs from catalog by any amount (over or under), a foreign currency, a due date earlier than the terms allow, letters printed where digits belong (such as `2O26`), an invoice dated in the future, an unknown vendor, a vendor name that does not exactly match the vendor list (look-alike letters included), fraud warning signs, a payee other than the vendor, text telling the system to approve, a credit memo, an amount in words that disagrees with the digits, a revision of an invoice already handled, an original whose revision is in the same batch (the batch is grouped by vendor and invoice number before anything is decided), the same goods and total under a new invoice number, a second invoice from one vendor in a week just under an approval limit, an unreadable file, or a bank that has not confirmed a payment (the next run retries it).
- **Rejected** when there is nothing to fix: a negative quantity or total, no product we buy, a product listed with no price, or an exact copy of an invoice already handled.
- **Paid** only when nothing is held or rejected.

**Approval tiers.** An invoice under $5,000 is approved automatically. From $5,000 to $25,000 the policy calls for VP sign-off, and over $25,000 for CFO sign-off. In the default run that sign-off is a rule: it approves any invoice that passed every check, and no person reviews it. The results page says so on each such invoice. With `--llm=live`, an AI approver and one critic (VP tier) or two critics (CFO tier) review the invoices no check flagged and can only approve or send to a person; that path is shown in `tests/test_llm.py` with scripted model replies and in [a replay of recorded Gemini responses](docs/evidence/llm-replay.txt).

## The LLM

The default run makes no LLM call and needs no key (the run log says `LLM: off`). `--llm=live` uses Gemini
(`GEMINI_API_KEY`) or xAI (`XAI_API_KEY`, after `pip install -r requirements-llm.txt`); Gemini was used because its
free tier fits a full recording run. `--llm=replay` uses the recorded responses in `fixtures/llm/` with no network, and
CI fails if any request has no recording. On the 12 realistic invoices the LLM lifts field accuracy from 113 to 118 of
132 ([output](docs/evidence/realistic-llm.txt)); on the 24 sealed ones, from 168 to 230 of 264 ([output](docs/evidence/sealed-llm.txt)). With a live model on the 28
attack invoices a grader wrote (void, pro forma, billed to another company, "pre-approved", and others), nothing the
answers hold or reject is paid, and with the text rules switched off the approver and critic still hold all four of
the void, pro forma, billed-elsewhere and pre-approved ones (`eval/blind_rules.py`).

## Tests and guards

CI runs, on a fresh clone and inside a network namespace with no route out: ruff and mypy, the browser end-to-end
suite, the verify scorecard (no worse than its last committed row), the unit tests, every score, two chaos runs, the
regression guards, the audit replay and a pay-twice check. [docs/PROOF.md](docs/PROOF.md) links each result.
[docs/decision-log.md](docs/decision-log.md) records each judgment call, who made it, and the evidence.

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

## Layout

```
run.sh                  one command: install, run, open the results page
review.sh               the review page where a person pays or rejects held invoices
main.py                 CLI (--invoice_path, --replay, --queue, --resolve, --llm)
dashboard.py            writes the results page; --serve runs the review page
templates/              the results page CSS and filter script
seed_inventory.py       inventory with catalog prices, vendor list
invoice_agents/
  domain.py             types, the policy table, owners, tiers
  ingest/               file -> Invoice: structured (JSON/CSV/XML), text and PDF readers, label tables
  normalize.py          dates, money, scan-error repairs, SKUs, invoice numbers
  validation.py         every check, each with a plain message and next step
  orchestrator.py       one invoice end to end; builds the reason and next steps
  progress.py           the five steps and the one that stopped an invoice, for the results page
  agents.py, llm.py     optional LLM extraction, approver and critics, recorded replay
  resolve.py            a person's answer to a held invoice, paid through the same idempotent payment
  payment.py            idempotent payment and mock bank
  store.py              SQLite reference data and ledger
  render.py             terminal output and replay
eval/                   gold.json, score.py, guards.py, reader.py, advisor.py, traps.py, mutate.py, chaos.py,
                        heldout/, heldout2/, realistic/, sealed/, adversarial/
e2e/                    fresh-clone end-to-end cases
scripts/evidence.sh     reruns every quoted command into docs/evidence/
.claude/skills/verify/  the verify scorecard and its feature map
docs/                   hand check, decision log, PROOF.md, case brief, evidence, screenshots
```


## Development history

This repository is the case's original commits plus one commit that adds the whole solution. The solution was built
in about 120 commits across 9 pull requests, then squashed into that one commit for submission. Commit hashes, pull request
numbers and branch names in `docs/decision-log.md`, `docs/hand-check.md`, `docs/evidence/` and the `eval/*/gold.json`
notes come from that history. It is kept at the tag `dev-history`, which `git clone` fetches, so `git show <hash>`
still works for any of them. `docs/evidence/second-run-before-fix.txt` was recorded from one of those old commits and
is not rerun by `scripts/evidence.sh`.
