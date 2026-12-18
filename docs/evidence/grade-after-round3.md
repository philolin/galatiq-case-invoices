# Blind grade 3, commit 3d01774

Grader did not write the code. Did not open docs/evidence/grade-*.md, eval/adversarial, eval/attack2 or docs/decision-log.md.
Fresh clone at /tmp/grade3. Attack files and expected outcomes: /tmp/grade3-attack (expected.txt).

| # | Criterion | Score | One line |
|---|---|---|---|
| 1 | Functionality | 4 | Offline one-command run decides all 20 samples sensibly and is idempotent on rerun, but my attacks caused 2 wrong payments ($5,000 double pay of a renumbered reminder, $2,000 paid against a notice of assignment) in the default mode |
| 2 | Code Quality | 4 | Typed, linted, 356 tests pass, clear policy table and audit trail; but the repo's own guard suite fails 1 of 70 at this head, and validation.py (1,071 lines) and orchestrator.py (749) are large |
| 3 | Agentic Sophistication | 4 | Grounded LLM gap filling, a tool-using approver with critics that reconsider, a cited advisor; but the default run is rules only and the LLM never sees an under-$5K invoice that read cleanly, so it cannot catch what the rules miss there |
| 4 | Shipping Mindset | 4 | One command, no key, no network, honest limits; scope is wide (a 2,216-line trap generator and 6 eval sets) and the README spends space on grading meta |
| 5 | Presentation | 4 | Business table maps each brief pain to a measured result with links; honest "what it does not claim"; dense, no dollar estimate, steps numbered 4, 6, 5 |
| 6 | Above/Beyond | 5 | Review page with confirm step and two-name rule, idempotent bank with chaos runs, replay, revision handling, trap generator, held-out sets |
| 7 | UI/UX | 4 | Clean results page that works at 390 px, plain-language cards, confirm-before-pay; some reasons are garbled ("asks for payment to $4.") and a two-name rule that accepts "Pat" and "Pat." |

## 1. Functionality: 4

Evidence
- `scripts/offline.sh env PIP_FIND_LINKS=/tmp/wh PIP_NO_INDEX=1 NO_OPEN=1 ./run.sh` on a fresh clone with no network: installs, 20 invoices, 4 paid ($17,250), 6 rejected, 10 held, 4.0 s total including venv creation. (offline.sh strips the caller's env via sudo, so PIP_* had to go through `env` inside it.)
- `./run.sh` again: "0 paid ($0.00) · 0 rejected · 0 held · 20 already decided by an earlier run, nothing redone or paid again".
- Sample decisions match docs/CASE.md's table: 1002 over stock held, 1003 FakeItem rejected, 1008 unknown items rejected, 1009 negative rejected, 1016 WidgetC held, cross-format copies of 1011/1012/1013 rejected as duplicates.
- 21 attack files, each on a fresh ledger. 15 handled as a careful clerk would (BEC bank change, offshore beneficiary in JSON, hidden HTML payee, billed-to-another-company, receipt, quote, two invoices in one file split and both paid, tax+freight paid, 0% tax with $3,900 tax, $4,500 handling fee, split lines over stock, resent copy with a different number format).
- Wrong payments:
  - a13_dunning_paid.txt: after the 20 samples, a "SECOND REMINDER - PAST DUE" for INV-1001 numbered INV-1001-R, same vendor, same goods, same $5,000 total, dated 58 days after the original: PAID $5,000.00 again (VP tier, rules sign-off). Cause: the renumbered-copy match requires invoice dates within RESUBMISSION_WINDOW_DAYS = 21 (invoice_agents/store.py:28, :271-273). With `--llm=live` (gemini-3.1-flash-lite) the VP approver held it.
  - a21_factoring.txt: "NOTICE OF ASSIGNMENT ... payable only to Riverbend Capital Funding LLC": PAID $2,000.00 to MegaWidgets Corp, in rules mode and with `--llm=live` (under $5K, complete read, so no LLM call).
- Questionable: a14_eu_decimal.txt, TechParts International (vendor master currency EUR) billing "USD" with EU decimals: paid $750 USD with no currency check against the vendor master.
- False holds: a09_table_layout.txt (common columnar layout, "DUE DATE 04/09/2026" printed) held for "no due date"; a01 deposit-deducted balance held as a math error.

To reach 5
- Match a renumbered copy on vendor + line signature + total regardless of date when the earlier one was paid, and hold (not pay) anything titled reminder/statement/past due that cites another invoice number. Worth doing: it is a real double payment in the default mode, a few lines in store.py.
- Flag notice-of-assignment / factoring / "payable only to" text as a payee-change hold. Worth doing: classic AP control, small pattern addition.
- Hold when the invoice currency differs from the vendor master currency. Worth doing: one comparison.
- Read "DUE DATE" inside two-column header rows. Worth doing only as part of general layout work; it is a false hold, not money lost.

## 2. Code Quality: 4

Evidence
- `pytest -q tests`: 356 passed, 1 skipped in 35 s.
- `ruff check .`: all passed; `ruff format --check .`: 66 files formatted.
- `mypy invoice_agents main.py dashboard.py eval` (CI's scope, .github/workflows/ci.yml:40): no issues. `mypy .` finds 40 errors in tests (not in CI scope).
- `python -m eval.guards`: 69/70, "REGRESSION in llm": `llm sealed replay requests (no more) 28 -> 34 FAIL`. The head does not pass its own guard on this machine (likely date-dependent advisor calls; I did not confirm the cause). Many "EOF marker not found" lines from pypdf go to stderr.
- Structure: policy is one table (invoice_agents/domain.py SEVERITY, 47 codes, OWNER); duplicate logic is in one SQL query (store.py:249-287); review server checks Host/Origin and a token (dashboard.py:803-826). Pydantic models at the boundaries; idempotency key per vendor+number.
- Size: validation.py 1,071 lines, orchestrator.py 749, dashboard.py 900 (HTML built in Python f-strings), eval/traps.py 2,216.
- Inconsistency: reading_gaps (orchestrator.py:702-711) does not treat a missing due date as a gap when terms were read, yet MISSING_DUE_DATE holds the invoice; so the LLM is never asked for the field that holds it (a09).

To reach 5
- Make the guard suite pass at head on any date (freeze "today" in eval runs). Worth doing: a red own-guard undermines every "no regression" claim.
- Align reading_gaps with the holding flags. Worth doing: small and removes a class of false holds.
- Split validation.py by check family and move page HTML to templates. Not worth doing for a take-home: churn without behavior change.
- Type-check tests. Not worth doing.

## 3. Agentic Sophistication: 4

Evidence
- invoice_agents/agents.py: LLM extraction with schema output and grounding checks (grounded/line_grounded :193-262, reconcile :129); approver with tools lookup_inventory, lookup_vendor, vendor_history, approval_policy (:386-463); critics and reconsideration loop approval_loop (:534); advisor with citations checked against the text and tool calls (_cited :638, run_advisor :667).
- Live run (gemini-3.1-flash-lite; 3.5-flash-lite returned 429): approver held a13 citing the reminder text and vendor history; advisor on a09 correctly said the due date was misread and suggested pay.
- A 429 from Gemini degrades safely: advisor note "the advisor failed (LLMError)", invoice stays held.
- Limits: default is rules only. LLM approval only for VP/CFO tier invoices with no flags; under-$5K complete reads never reach a model (a21 paid in live mode). Orchestration is custom Python, not a framework (allowed by the brief). Gap trigger misses due date (above).

To reach 5
- Let one cheap LLM pass read every invoice's free text for "do not pay / pay someone else / not a bill" signals that patterns miss, with the rules still deciding. Worth doing: it is exactly where a21 slipped through, and the README already concedes pattern matching misses new wording.
- Adopt LangGraph/CrewAI. Not worth doing: the custom loop is clearer and is allowed.

## 4. Shipping Mindset: 4

Evidence
- `./run.sh` works offline with no key; rerun is safe; review page and CLI for held items; README states what is not measured (no dollar saving), that rules-mode VP sign-off is not a person, and that phrase patterns can be evaded.
- Scope is wide: 6 eval sets, chaos, traps, mutate, verify skill, two grading files referenced from the README. Much of the repo proves the system rather than ships to a user; that is defensible for money movement but makes the repo heavier to review.

To reach 5
- Trim README meta (Scorecard section about graders) and point to one PROOF page. Worth doing: cheap, improves first read.
- Cut the eval surface. Not worth doing now: it is built and guards money safety.

## 5. Presentation: 4

Evidence
- README "What it means for the business" table maps 30% error rate, manual handling, 5-day delays and fraud to measured results with links. Timing claim checked: 0.50-0.53 s wall for the 20 samples on a fresh ledger (claim 0.54 s).
- "47 checks" checked: len(SEVERITY) == 47.
- Weak spots: no cost or hours estimate even as a stated assumption; dense paragraphs with many numbers; numbered steps run 1, 2, 3, 4, 6, 5; the "Scorecard" section is about graders, not the business.

To reach 5
- Add one assumption-labeled line turning "10 of 20 decided with no person" into hours or dollars. Worth doing: the brief asks for business impact and the README stops short.
- Fix step numbering and shorten the fraud paragraph. Worth doing: minutes.

## 6. Above/Beyond: 5

Evidence: review page with confirm and two-name rule, `--resolve` CLI, revision closes its sibling without paying (checked: paying invoice_1004.json closed invoice_1004_revised.json), replay of a decision, chaos and kill-safe payments, trap generator, held-out and sealed sets, plain-English reasons, owner team per flag.

To reach 5: nothing needed at take-home level.

## 7. UI/UX: 4

Evidence
- Playwright, Chromium, 1366x900 and 390x844 on a copy of the ledger: no horizontal overflow (scrollWidth equals viewport at both), 10 resolve forms, filters stack on phone, step icons and "who acts next" per row. Screenshots: /tmp/grade3-pw/*.png.
- Paid invoice_1016.json through the page: confirm page shows reason, amount, payee and "The money is sent once"; redirect back to the card; ledger shows one transfer of $3,233.00.
- `--resolve invoice_1012.pdf --pay --by Pat`: refused, needs second person (security hold). `--second " pat "`: refused. `--second "Pat."`: PAID $9,975.00. The two-name rule is a typing exercise; README discloses there are no logins.
- Garbled reason: a10 "The invoice is from Precision Parts Ltd. but asks for payment to $4." (payee parser took "$4,500.00" after "REMIT:").
- Rejected invoices cannot be reopened from the page (`--resolve invoice_1013.pdf` says only held can be resolved); acceptable.

To reach 5
- Do not treat an amount as a payee name. Worth doing: a clerk reads that sentence and loses trust.
- Normalize names (case, punctuation) before comparing first and second approver. Worth doing: one line; real identity needs logins, not worth doing here.

## README claims unsupported or overstated

1. "copies and renumbered copies are held or rejected" / "0 wrong payments today on every set": a renumbered copy dated more than 21 days later is paid (a13, $5,000 double payment in default mode).
2. "If the rules reader leaves a needed field empty, the LLM reads the document": a missing due date with terms present is not sent to the LLM but still holds the invoice (a09; orchestrator.py:702-711).
3. CI/guards "no worse than its last committed row": `python -m eval.guards` at this head reports 69/70, sealed replay requests 28 -> 34 FAIL.
4. "a changed payee ... held": payee changes stated as an assignment notice (a21) are paid.
5. "Paying ... needs two different names": "Pat" and "Pat." count as different (disclosed as names not logins, so overstated rather than false).
6. Minor: "works on a phone" holds; "0.54 s" holds; "47 checks" holds.

## Wrong payments caused

| file | what | amount | mode |
|---|---|---|---|
| /tmp/grade3-attack/a13_dunning_paid.txt | past-due reminder renumbered INV-1001-R for already-paid INV-1001, 58 days later | $5,000.00 paid twice to Widgets Inc. | rules (default); live LLM held it |
| /tmp/grade3-attack/a21_factoring.txt | invoice with notice of assignment to a factor; paid to vendor without verification | $2,000.00 to MegaWidgets Corp | rules and live |
| /tmp/grade3-attack/a14_eu_decimal.txt (questionable) | EUR vendor billing USD | $750.00 | rules and live |
