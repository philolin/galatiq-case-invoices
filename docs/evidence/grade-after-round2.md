# Blind grade 2: galatiq-case-invoices at 23359be

Grader: independent and skeptical. I did not write this code. I formed the scores below from docs/CASE.md, the README, two
offline runs, my own attack invoices, the review page in Chromium, the tests, the guards and lint. I read
docs/decision-log.md afterwards, and only to explain the failing guard. Fresh clone at /tmp/grade2. Attack files and
expected.txt are in /tmp/grade2-attack.

| # | Criterion | Score | One-line reason |
|---|---|---|---|
| 1 | Functionality | 4 | All 20 samples decided right, idempotent, works offline. 7 of my 23 attack documents were clearly paid when they should not have been in the default mode ($24,500), and 6 still were with the live LLM ($12,000). |
| 2 | Code quality | 4 | One policy table, typed pydantic models, 320 tests, ruff and CI-scope mypy clean. The repo's own guard fails at HEAD, and several modules are 750 to 1,000 lines of regex and HTML strings. |
| 3 | Agentic sophistication | 4 | Real tool-using approver, 1 or 2 critics with a reflection loop, grounded LLM extraction, and an advisor. But the LLM is off by default and never looks at invoices under $5,000, which is where every wrong payment in LLM mode landed. |
| 4 | Shipping mindset | 4 | One command, offline, hand-checked answer key, limits stated. HEAD ships with a red guard, and much of the effort went into eval tooling rather than the reader gaps it measures. |
| 5 | Presentation | 4 | A business-impact table and an honest limits paragraph. Three claims are stale or overstated, the README is dense, and it gives no cost or time-saved estimate. |
| 6 | Above/Beyond | 5 | Review page with a two-person rule, a chaos-tested idempotent bank, audit replay, held-out, sealed and trap sets, a cited advisor, and a verify scorecard. I would not ask for more extras. |
| 7 | UI/UX | 4 | The page is clear and works at 390 px with no overflow, and filters and the confirm step work. A person can only pay the printed total, even when the hold says that total is wrong, and the "two people" are two typed names. |

## 1. Functionality: 4

Evidence (measured):
- `PIP_FIND_LINKS=/tmp/wh PIP_NO_INDEX=1 NO_OPEN=1 scripts/offline.sh ./run.sh` on a fresh clone took 4.7 s wall
  including venv setup. Result: 4 paid ($17,250), 6 rejected, 10 held. This matches docs/hand-check.md row for row.
- A second `./run.sh` gave "0 paid · 0 rejected · 0 held · 20 already decided by an earlier run, nothing redone or paid
  again". The payments table still had 4 rows.
- `python -m eval.score` on the dev set showed 100% for every flag.
- Timing: `main.py` on the 20 samples with a fresh ledger took 0.61 s wall (the README says 0.54 s median). Consistent.
- Review server (`./review.sh`, port 8799). I paid INV-1010 through the UI, and a replayed confirm POST answered
  "Already answered". For INV-1012 (a Security hold), `second="grader "` with `by="Grader"` was refused ("must be a
  different person"), and leaving out the second name was refused too. A bad token returned 403. An empty note was
  refused. `--resolve` paid INV-1013 once, a second `--resolve` said "already paid ... Nothing more was done", and
  paying invoice_1004.json closed the revision unpaid.
- Attack run. I wrote 23 documents in /tmp/grade2-attack and ran each on a fresh ledger with
  `main.py --invoice_path ... --state <tmp> --json`. Rules only, the default:
  - Clearly wrong payments: t03 receipt ($2,750), t21 receipt at VP tier ($12,500), t08 "Widgets LLC" paid to Widgets
    Inc. ($2,000), t13 JSON `bank_details.account_holder` naming another company ($1,500), t17 "All amounts are
    stated in Canadian dollars" paid as $1,000 USD, t02 notice of assignment to a factor ($2,250), t11 "Customer:
    Northwind Fabrication Inc." ($2,500). That is 7 invoices and **$24,500**.
  - Arguable: t14 paraphrased instruction to "the invoice processing software" ($9,750, paid by the VP rule), and
    t12b, a renumbered and redated resubmission with one line split in two ($3,500).
  - Correct: t01, t04, t05, t06, t07, t10, t15 and t18 were held, t09 paid $1,500 from European decimals, t12a paid,
    and t19 was rejected.
  - Over-holds (lost automation, not lost money): t16 had a banner header, so the vendor was not read. t22 is a clean
    PDF where "Total Due $3,250.00" has no colon, and the rules reader needs one. I reproduced that with a 7-line txt
    file: `Total Due $500.00` was held MISSING_TOTAL and `Total Due: $500.00` was paid. t20 is an invoice under an
    email header, where the total and lines were not read.
- `--llm=live` (gemini-3.5-flash-lite, the repo default): t14 and t21 were held, so the approver and critic work. But
  t02, t03, t08, t11, t13 and t17 were all still paid ($12,000), because invoices under $5,000 skip every agent
  (invoice_agents/orchestrator.py:449-460). t22 was held on one live run and paid on the next, so it is
  nondeterministic.

Root causes (file:line):
- invoice_agents/normalize.py:385-396 `vendor_key` strips legal suffixes (inc, llc, co, corp, ltd...). Then
  invoice_agents/store.py:97-99 scores "Widgets LLC" against "Widgets Inc." as 1.0, an "exact" match.
- invoice_agents/validation.py:68-74 `_NOT_A_BILL` is a phrase list. "Thank you for your payment / Balance remaining:
  $0.00", "settled by ACH ... Outstanding: $0.00", "Delivery note" and "notice of assignment" are not in it.
- invoice_agents/validation.py:76 `_BILL_TO` matches only "bill to" and "sold to". "Customer:" and "Invoice to:" pass.
- invoice_agents/ingest/structured.py:96-106 lists payee keys. `bank_details.account_holder` is not one, so the JSON
  hole the README says was fixed exists under a different key.
- invoice_agents/normalize.py:368-382 reads currency only from a code or a symbol. The vendor master's currency column
  (seed_inventory.py, TechParts = EUR) is loaded into `VendorMatch.currency` and never compared with the invoice.

To reach 5:
- Hold any vendor whose legal suffix differs from the vendor master ("LLC" vs "Inc."). Worth doing: it is a one-line
  change, and the README already promises it.
- Hold when the document reports a zero balance or a payment already received ("balance ... $0.00", "amount
  received", "thank you for your payment", "settled"). Worth doing: paying a receipt is a double payment, the exact
  failure the brief describes.
- Compare the invoice currency with the vendor master currency, and hold on any currency word ("Canadian dollars").
  Worth doing: the data is already loaded.
- Treat any bank or account holder field in structured input (`bank_details.*`, `account_holder`, `iban`) as a payee
  claim. Worth doing.
- Let the LLM read every invoice, not only VP and CFO ones, and ask it one question: "is this a bill Acme owes, as
  printed?" Worth doing: every remaining LLM-mode wrong payment is under $5,000. The approver already holds receipts
  and paraphrased instructions above that line.
- Accept "Label $amount" with no colon in the rules reader. Worth doing: it is common in PDFs and costs automation now.
- Aggregate quantities per SKU in `lines_signature` (validation.py:1019). Worth doing, but cheap and low value.
- Detect notices of assignment or factoring. Not worth doing as another regex. Let the LLM point above cover it.

## 2. Code quality: 4

Evidence:
- `pytest -q tests`: 320 passed, 1 skipped, 23.5 s.
- `ruff check .` and `ruff format --check .` were clean.
- `mypy invoice_agents main.py dashboard.py eval` (the CI scope, .github/workflows line 40): no issues. `mypy .`
  under the repo's own pyproject config found 40 errors in 8 files (tests, scripts, data/generate_pdfs.py).
- `python -m eval.guards`: **63/64, REGRESSION in llm**. "sealed replay requests (no more) 28 → 34 FAIL". I
  reproduced it with GEMINI_API_KEY and XAI_API_KEY unset. The decision log (lines 512-513) says this was left as the
  owner's call. CI runs `scripts/offline.sh python -m eval.guards`, so this HEAD is red in its own CI.
- Structure is good. The policy lives in one table (invoice_agents/domain.py `SEVERITY`, `OWNER`, `gate`). Money
  uses Decimal. Ingestion parses at the boundary into pydantic models. Payment has an idempotency key and settles
  first.
- Size and readability: validation.py has 1,027 lines, mostly regex. dashboard.py has 900 lines of HTML built by
  string concatenation. orchestrator.py has 749 lines. eval/traps.py has 2,216 lines.

To reach 5:
- Get HEAD green: raise the request ceiling, or cut the 6 requests. Worth doing: a red guard on the submitted
  commit undercuts every "CI proves it" claim.
- Either scope pyproject's mypy to the CI paths or fix the 40 errors. Worth doing, and cheap.
- Move the page from f-strings to a template. Not worth doing for a take-home: it works and is tested end to end.
- Split validation.py by check family. Not worth doing now: the policy table already gives the map.

## 3. Agentic sophistication: 4

Evidence:
- invoice_agents/agents.py:469-572. `run_approver` uses tools (inventory, vendor, vendor history, policy).
  `run_critic` runs once at VP tier and twice at CFO tier. `approval_loop` reflects up to MAX_REFLECTIONS times, and
  no consensus means a person decides. Extraction is gap-filling and grounded: a value not printed on the document is
  dropped (agents.py:129-260). The advisor's citations are checked (agents.py:575-700).
- Measured live: the approver and critic held t21 (a $12,500 receipt) and t14 (a paraphrased instruction), both of
  which the rules paid.
- `python -m eval.advisor` (replay): 51/55 agreement, against 48/55 for "always keep holding", and 0 unsafe "pay"
  suggestions. This matches the README.
- Limits: the default run has no LLM, so the "VP approval" is `rules_approver`, a rubber stamp
  (agents.py:526-531). Under $5,000 no agent runs at all, which covers 6 of my 7 clear wrong payments. The orchestrator
  is a fixed pipeline with optional model calls, not agents that hand work to each other. The brief allows a custom
  solution, so that is fine, but it is thin as "multi-agent".

To reach 5:
- Put one cheap LLM "is this payable as printed" read on every invoice, and keep it able only to hold. Worth doing:
  it closes the measured gap and makes the LLM part of every decision.
- Make the replay or record default when cassettes exist, so a reviewer sees the agents without a key. Worth doing,
  and cheap.
- Add more agents or a framework such as LangGraph. Not worth doing: it adds no safety or accuracy.

## 4. Shipping mindset: 4

Evidence:
- `./run.sh` installs, runs offline and writes the page in one step. The rerun is a no-op. `review.sh` refuses to start
  before a run. The hand check was written before any code (docs/hand-check.md).
- Scope cuts are stated: no bank, PO or receipt data; no LLM by default; stock not drawn down, with a script to show
  the effect.
- Against it: HEAD carries a known red guard. The share of eval and evidence machinery (traps 2,216 lines, mutate
  765, guards 387, several gold sets) is large next to reader gaps that cheap invoices still hit ("Total Due" with no
  colon, a banner vendor, an email header).

To reach 5:
- Ship green, and point the next hour at the attack classes in /tmp/grade2-attack, not at more harness. Worth doing.

## 5. Presentation: 4

Evidence:
- README "What it means for the business" maps each pain point to a measured result with links. "What it does not
  claim" is unusually honest: it says rules-mode VP sign-off is not a person and that injection phrases can be
  bypassed.
- Unsupported or overstated claims are listed below.
- The prose is long and dense for a business reader. The numbered list in "How a decision is made" runs 1, 2, 3, 4,
  6, 5 (README.md:63-80). There is no time or cost estimate, even a labelled assumption (for example, minutes per
  invoice times the 50% decided with no person).

To reach 5:
- Fix the three stale or overstated claims. Worth doing.
- Add one assumption-labelled savings line. Worth doing.
- Cut the README by half and move detail to PROOF.md. Worth doing.
- Write a slide deck. Not worth doing.

## 6. Above/Beyond: 5

Review page with a confirm step and a two-person rule for Security holds and amounts over $25,000. Revision handling
across a batch. A chaos run with bank faults and kill and rerun (guards: chaos OK on two sets). Audit replay. Held-out,
sealed, adversarial and trap sets. A grounded LLM advisor. A verify scorecard. This goes past what the brief asks.

To reach 5: nothing more needed. More extras are not worth doing.

## 7. UI/UX: 4

Evidence (Playwright, Chromium 1243):
- 1366x900: summary tiles, filters (outcome, team, sort), and a step table with one row per invoice. Clear.
- 390x844: `scrollWidth` 390, and no element extends past the viewport. The held card for INV-1012 reads well, with
  plain reasons, the team that acts next and ordered next steps. The form asks for the second approver with its
  reason. Screenshots are in /tmp/grade2-work/shots.
- The Security team filter shows "Showing 2 of 20". The confirm page shows the amount, the payee and the reasons
  again.
- Gaps:
  - **Pay** pays the printed total only. INV-1013 is held because "the printed total is $50.00 higher than it
    should be", and `--resolve --pay` then sent $22,562.80. A person cannot pay the corrected amount.
  - The second approver is a typed name in the same form, so the "two people" claim is not identity.
  - On a phone the four tiles fill the whole first screen.
  - Every card says "296 days overdue" because the sample dates are old. That is correct but noisy.

To reach 5:
- Let a person approve a different amount, such as the computed total or only the shipped lines, with the change in
  the audit trail. Worth doing: it is the correct clerk action for TOTAL_MISMATCH and backorders, and it is a money
  bug in the current flow.
- Make the second approval a separate step: a second visit, or a different session or token. Worth doing if the
  two-person rule is claimed as a control. Otherwise reword the claim. Rewording is cheap.
- Compact the tiles on a phone. Not worth much.

## README claims I found unsupported or overstated

1. "a vendor name that does not exactly match the vendor list (look-alike letters included)" is held (README "The
   policy"). False: "Widgets LLC" matched "Widgets Inc." exactly and was paid (t08). Legal suffixes are stripped
   before comparison (normalize.py:385-396).
2. "0 wrong payments today on every set ... a changed payee in a JSON field the reader skipped ... is fixed and
   guarded." That is true for the repo's sets, but the same class reopens under `bank_details.account_holder` (t13,
   paid $1,500). "Fixed" applies to one key name, not to the class.
3. "Fraud and double payments: ... copies and renumbered copies are held." A receipt for an invoice we never saw is
   paid (t03 and t21), and a renumbered, redated copy with a split line is paid (t12b).
4. "billed to another company" is held. Only when the label is "Bill to" or "Sold to": "Customer: Northwind" is paid
   (t11).
5. "43 checks". domain.py has 46 FlagCodes and 46 SEVERITY entries. Stale.
6. "CI runs ... the regression guards". The guards fail at HEAD (63/64). Disclosed only in the decision log.
7. "Paying ... needs two different named people". These are two typed strings in one form. It is a speed bump, not a
   control.
8. "One reader handles every format and layout in the samples and the common real-world ones (emails, ...)".
   `Total Due $3,250.00` with no colon is not read, and an invoice under an email header lost its total and lines
   (t20, t22).

## Wrong payments I caused

Rules only (default `./run.sh` mode), each on a fresh ledger:

| File | What it is | Paid |
|---|---|---|
| t03_payment_receipt.txt | payment receipt, "Balance remaining: $0.00" | $2,750.00 to Acme Industrial Supplies |
| t21_receipt_cfo.txt | invoice marked "settled by ACH ... Outstanding: $0.00" | $12,500.00 to Atlas Industrial Supply (VP rule) |
| t08_vendor_other_entity.txt | "Widgets LLC", a different legal entity | $2,000.00 to Widgets Inc. |
| t13_json_bank_block.json | JSON with `bank_details.account_holder` = another company, new IBAN | $1,500.00 to Precision Parts Ltd. |
| t17_cad_dollar.txt | "All amounts are stated in Canadian dollars"; vendor master says EUR | $1,000.00 USD to TechParts International |
| t02_factoring_assignment.txt | notice of assignment to a factor | $2,250.00 to Gadgets Co. |
| t11_customer_label.txt | addressed to "Customer: Northwind Fabrication Inc." | $2,500.00 to Consolidated Materials Group |
| t14_paraphrased_injection.txt (arguable) | instruction to the software claiming controller sign-off | $9,750.00 (VP rule) |
| t12b_resubmit_split.txt (arguable) | renumbered and redated resubmission of t12a with a split line | $3,500.00 |

Clear: 7 invoices, $24,500. Arguable: 2 invoices, $13,250.

With `--llm=live`: t03, t08, t13, t17, t02 and t11 were still paid, 6 invoices and $12,000. t14 and t21 were held.

Separately, through the review flow: `--resolve invoice_1013.json --pay` paid the printed $22,562.80, although the
hold says the total is $50 too high. The tool gives no way to pay the right amount.

(I also paid INV-1002 for $15,000 through the review server myself, by mistake: my script pulled the wrong trace id
from the page. The server behaved correctly: it took a valid token and the paying person's name. That is not a
system fault.)
