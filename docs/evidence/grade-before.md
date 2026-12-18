# Grade: Acme invoice pipeline (branch claude/project-thread-qy84pw, HEAD 2ec97a3)

Graded on a fresh clone at /tmp/grade-before-clone against the seven criteria in docs/CASE.md. The bar is a senior AI-engineer hire: 5 means nothing a reviewer could reasonably ask for is missing.

| Criterion | Score | One-line reason |
|---|---|---|
| Functionality | 3 | Runs end to end offline and never pays wrongly, but half the samples end "held" with no way to finish them, and the default parser fails on realistic layouts it has not seen. |
| Code quality | 3 | Strong domain model, Decimal money, idempotent payment and behaviour tests, but dense 200-300 char lines, 68 mypy errors, no lint or type check in CI. |
| Agentic sophistication | 2 | The LLM is off by default, the approver only ever sees invoices every rule already passed, and the recorded approval and critic responses no longer replay. |
| Shipping mindset | 4 | One command, offline, idempotent, chaos-tested, CI. Effort went to traps and evidence rather than closing the hold loop. |
| Presentation | 3 | Every claim links to evidence, but the README is dense, makes the reader hunt, and its "business impact" counts synthetic dollars. |
| Above/Beyond | 4 | Trap generator (51 traps, 24 layouts), held-out sets, chaos run, audit replay, verify scorecard. |
| UI/UX | 3 | Plain-language reasons and a named team per invoice are excellent, but the page is a static report: no action, no filter, jargon in the details, and it overflows on a phone. |

## Functionality (3)

Evidence:
- `NO_OPEN=1 ./run.sh` ran in 6 s on a fresh clone: 4 paid ($17,250), 6 rejected, 10 held. The second run printed "20 already decided by an earlier run, nothing redone or paid again". Measured.
- `python -m eval.score --strict`: 20/20 decisions, 220/220 fields, 0 wrong payments. The gold is the author's own hand check of the same 20 files the parser was written against, so this proves consistency, not generalization.
- Fresh trap seeds I generated (`eval.traps --seed 9137` and `--seed 555`, `--with-blind-layouts`): 117/118 each, 0 wrong payments. One miss each: a "yamlish" layout read as nothing, and a CSV line discount misread (`t050_line_discount_csv_table.csv`). These come from the author's own generator, so they share the author's idea of what an invoice looks like.
- Four invoices I wrote by hand in ordinary email and remit-to styles (/tmp/gr-adv/inv): all four held. Two were clean and payable. `a1.txt` took the vendor from the signature line ("Accounts Receivable, Widgets Inc." → UNKNOWN_VENDOR) and missed "Payment due within 30 days". `a2.txt` ignored "Remit To: Gadgets Co." (MISSING_VENDOR), and the date parser swallowed the rest of the line ("March 3, 2026   Terms: Net 30   Due: April 2, 2026" → UNPARSEABLE_DATE). `a3.txt` read no lines and no total from "Item: GadgetX  Qty: 2 ...". `a4.txt` did not parse "WidgetA x 2 @ 250 = 500". It fails safe (nothing wrongly paid), but the brief says "Expect unstructured text", and the default path cannot read it. docs/decision-log.md §3 admits this (alt2 layouts: 36% field accuracy).
- Holds have no way to finish. The page says "accounts payable pays or turns down the invoice by hand; this system does not do that last step." There is no `--approve`, `--release` or resolve command (grep finds none), and review_queue status only moves to `retried`. On the samples, 10 of 20 invoices stop there for good.
- INV-1004 and its revision hold each other: the original is held because the revision is in the batch, and the revision because it "revises invoice_1004.json, which was already held". Neither can ever be paid without leaving the system.
- The brief's own command, `python main.py --invoice_path=...`, needs `seed_inventory.py` to run first. Without it every invoice is held as INVENTORY_UNAVAILABLE. Neither the README nor `--help` says so.

To reach 5, in order of impact:
1. Add a resolution step: `main.py --resolve <trace> --decision pay|reject --note ...` (or buttons on a local page) that writes to the audit trail and goes through the same idempotent `pay()`. Then held invoices can actually be completed.
2. Make the LLM extraction path the default whenever a key or cassette exists, and record a cassette for a set of genuinely unseen, human-written invoices (like a1-a4). Show the field accuracy on that set with and without the LLM.
3. Teach the text parser `Remit To`/`From:`, `due within N days`, `Item: X Qty: N`, and `X x N @ P = A`. Add a test for each layout.
4. Auto-seed the inventory from main.py when inventory.db is missing, or exit with a clear error.

## Code quality (3)

Evidence:
- Good: one policy table (`invoice_agents/domain.py` SEVERITY, 43 codes, all mapped; checked). Money is Decimal. Pydantic models at the boundaries. An append-only audit trail. Payment has an idempotency key and settles pending payments first (`orchestrator.py` `decide`). Tests assert behaviour, for example `tests/test_money_safety.py::test_resuming_a_pending_payment_with_a_different_amount_is_refused`. 183 passed and 1 skipped in 7 s.
- Lines are very dense: 212 lines over 140 chars in invoice_agents/ and dashboard.py. The longest are 323 chars (`ingest.py`), 262 (`agents.py`) and 241 (`validation.py`). Many lines pack 3-4 clauses or conditional expressions, for example `orchestrator.py` `_run_unit` and `_finish`.
- `mypy --ignore-missing-imports invoice_agents` reports 68 errors (33 union-attr, 13 arg-type, 8 call-arg). Most are Optional narrowing; the one I checked (`render.py:170`, `Flag` without `action`) is a false positive because `action` defaults to None, but the noise hides any real ones. `ruff --select E,F,B` reports 37 (11 E741 single-letter `l`, 4 B905 zip without strict). CI runs neither.
- Layering leaks: the orchestrator runs raw SQL on `self.ledger.conn` (`SELECT * FROM payments WHERE ...`, twice). `_json` imports json inside the function. `RunResult` carries `payment: dict[str, Any]` and not a typed model.
- `ingest.py` has 938 lines of label-driven regex parsing in one module. This is where the generalization failures above come from.

To reach 5:
1. Add ruff and mypy (strict on invoice_agents) to CI, and fix the 68 type errors. Type `payment` as a model.
2. Reformat to roughly 110 columns, and break the longest expressions into named steps.
3. Move the payment queries into `Ledger` methods, and split `ingest.py` by format family.

## Agentic sophistication (2)

Evidence:
- The "agents" for read, validate and pay are deterministic functions called in sequence by a custom `Pipeline` (`orchestrator.py`). Only extraction and approval use an LLM, and the default is `--llm=off`.
- The approver plus 1-2 critics with reflection is real code: `agents.py` `approval_loop`, with tool calls `lookup_inventory`, `lookup_vendor`, `vendor_history`, schema-validated `submit_decision`, and a deadlock that goes to a human. `tests/test_llm.py` covers it with a scripted model.
- By design the approver only sees invoices with zero review or reject flags (`gate(flags)` runs first; POLICY_TEXT says "Anything a check flags never reaches you"). On the samples that is 2 invoices (1001, 1015). The LLM cannot hold, reject, or reason about anything the rules caught. The "reflection or critique loop" the brief asks for therefore decides almost nothing.
- **The recorded approval no longer replays.** `main.py --llm=replay` on the samples gives audit events `('approve','llm','skipped',2)` followed by `vp-rules approve`. The 13 `submit_decision` and 13 `submit_critique` cassettes in fixtures/llm/ were recorded with an older POLICY_TEXT ("Always escalated to at least VP: new or unknown vendor...") and no longer hash-match. fixtures/llm was last changed 05:26 and agents.py at 15:49 on the same day. docs/evidence/llm-replay.txt shows only extraction scores. CI never runs `--llm=replay`, so nothing caught this.
- With the LLM on, extraction gets worse: 216/220 fields against 220/220 rules-only (subtotal wrong on 4 invoices, docs/evidence/llm-replay.txt).
- Good: grounding check (`agents.reconcile` and `grounded`) throws out LLM values that are not printed on the document, schema retry with error feedback, and a fail-safe to a human on LLM errors.

To reach 5:
1. Re-record the cassettes against the current prompts. Add a CI step that runs `--llm=replay` and fails on any CassetteMiss.
2. Give the agents real decisions. Let the approver and critic reason over the REVIEW-severity flags (for example a price over catalog marked "rush order", or a revision with a PO amendment note) and propose approve, reject or hold with cited tool evidence, while rules still veto payment. Report agreement with the gold.
3. Use the LLM where rules fail: route documents whose parse confidence is low or that are missing fields to LLM extraction, and show the lift on unseen layouts.
4. Use Grok as the brief asks (the adapter exists; record one Grok cassette), or explain the provider choice in the README's first screen.

## Shipping mindset (4)

Evidence:
- One command, installs itself, refuses Python below 3.11, works with no key and no network. Rerunning is idempotent (verified above). CI runs offline in a network namespace (`.github/workflows/ci.yml`) with e2e, scores, two chaos runs and a pay-twice check.
- docs/decision-log.md records cuts and their costs (LangGraph not used, measured; no OCR).
- Against that, the scope choices favour proof over product: about 1,600 lines of trap generator, three held-out sets and a verify skill, while the hold queue (half the volume) has no resolution path, and the LLM core of the brief is optional and stale.
- The CI link points to the workflow file, not a passing run. There is no remote, so I could not confirm CI is green.

To reach 5: close the hold loop (above) before more traps. Link a green CI run or add a badge. Cut evidence files nobody needs (there are 22 in docs/evidence).

## Presentation (3)

Evidence:
- Strengths: the scorecard table maps claims to criteria. Every number links to saved output. The decision log is candid ("Not measured", "parser does not generalize").
- The README is 155 dense lines. A reviewer meets "Scorecard", then "Business impact", then "Run it", and has to hunt for what the system actually does and how. The architecture diagram sits near the bottom. Jargon reaches the business reader: idempotency key, gold, seed 4721, SEVERITY, network namespace.
- "Business impact, measured" adds synthetic generator invoices to real ones: "86 payments worth $241,033.20" and "kept $59,683.43 ... from being paid". Those dollars are made up by the test generator, not business value. Nothing ties back to the brief's numbers ($2M a year, 30% error rate, 5-day delay). The only labour estimate is "15 hours per 118 invoices" on an assumed 10 min per invoice.
- No short demo (GIF or video) and no one-paragraph executive summary.

To reach 5:
1. Open with 5 lines: the problem, what it does, the result on the samples, what a clerk still does, and one command.
2. Rebuild the impact section around the brief: payment error rate before and after (30% vs 0 wrong on samples), touchless rate on the real samples (4/20 paid with no person, 16 routed with one named step), cycle time, and a clearly labelled $ model. Drop the synthetic dollar totals or label them as test data.
3. Move the architecture diagram and "how a decision is made" above the proof tables. Push evidence tables to a separate docs/PROOF.md.
4. Add a 60-second screen recording of run.sh and the results page.

## Above/Beyond (4)

Evidence: `eval/traps.py` (51 traps; checked by counting trap names in the intent file), `eval/mutate.py`, held-out sets with a recorded first blind score, `eval/chaos.py` (bank faults, killed process), `--replay` that re-derives a decision from its trail, prompt-injection and look-alike-vendor detection, revision grouping, the verify scorecard skill, and e2e tests in Chromium (92 per docs/evidence/e2e.txt).

To reach 5: the extras test the author's own synthetic world. Add a small set of real-world-style invoices written by someone else (or public sample invoices) and report on them. Add a hold-resolution UI. Add an LLM-on versus LLM-off comparison on unseen layouts.

## UI/UX (3)

What I saw (Chromium, 1366x900 and 390x844, var/dashboard.html after two runs):
- Good: three totals at the top, then a step table with a plain reason ("Quantity over stock, due earlier than terms") and a team badge ("Purchasing", "Security"). Each card says Why, Next step per team, and Money ("Not paid" or "Paid $5,000.00 to Widgets Inc. (transfer TX-...)"). VP-tier paid cards say honestly that "no person reviewed it". A clerk knows what happened and who acts for every invoice.
- The page cannot do anything: 0 buttons, 0 inputs, 0 scripts. There is no search, no filter by team, no sort by due date, and no way to mark a hold done. A clerk cannot work the queue from it.
- The five-step map adds little: every held or rejected invoice stops at "Validate" (16 of 16), and Read and Extract are always ticked.
- Jargon in the expanded details: "policy:gate needs_human Held for a person by rule: DUE_BEFORE_TERMS, QTY_EXCEEDS_STOCK", and "Recheck this decision: python main.py --replay 959c57dc45bd".
- Contradictory or awkward copy: INV-1009 says "Find out which vendor sent it" and then "Ask the vendor to resend". Mismatches read "$1,250.00 too little" and "$110.00 too little", where the direction is unclear.
- Mobile: document width is 789 px in a 390 px viewport, so the table scrolls sideways.
- No due date or urgency column, so a clerk cannot see what to work first.
- The terminal table at 80 columns (piped without COLUMNS) drops the vendor and why columns and cuts "HELD FOR REVIE".

To reach 5:
1. Serve a small local page (or add CLI commands) with per-invoice actions: approve and pay, reject with a note, mark resolved. Each writes to the audit trail.
2. Add filter by team and outcome, sort by due date, and a "due in N days" column.
3. Replace codes and CLI hints in the details with plain words, and keep codes in a collapsed "technical" block.
4. Make the table responsive (stacked rows under about 700 px).
5. Use the step map for more than Validate, or drop it for a simpler status line.

## Claims not supported

- "a replay of recorded Gemini responses" shows the AI approver and critics: false at HEAD. Replay skips approval (CassetteMiss) and uses the rules approver. docs/evidence/llm-replay.txt shows extraction only.
- "`--llm=replay` ... still matches the gold on all 20": true, but only because approval falls back to rules. Field accuracy drops to 216/220.
- "Business impact, measured ... 86 payments worth $241,033.20 ... kept $59,683.43": the dollars come mostly from synthetic generated invoices, not business data.
- "the first and only blind score was 106 of 118": cannot be verified from the repo. The generator, the parser and the "hand-written" gold share one author. Fresh seeds of the same generator score 117/118, but realistic hand-written layouts score 0/2 on clean invoices (a1, a2).
- "A results page a non-technical reader can act on": they can read it, but they cannot act in it, and the system has no step for acting on a hold.
- "The approver is called only for an invoice that no check held or rejected" is true, and it is the reason the agentic claim is weak. The README presents it as a safety feature without saying it leaves the LLM almost nothing to decide.
- "[CI](.github/workflows/ci.yml)" as proof: it links the YAML, not a run.

## Bugs found

1. Stale LLM cassettes. Approval and critique replays miss since the POLICY_TEXT change (`agents.py` POLICY_TEXT against fixtures/llm/*.json). This fails silently: the note goes to the run's notes, and the outcome is unchanged.
2. Revision deadlock: INV-1004 and INV-1004 revised hold each other with no way to resolve.
3. `tier_for(None)` gives VP: `a3.txt` with no readable total shows tier VP.
4. (Withdrawn after checking: `render.py:170` is safe, `Flag.action` defaults to None; `--replay` reproduces.)
5. Running main.py directly on a fresh clone without `seed_inventory.py` holds everything as INVENTORY_UNAVAILABLE, with no hint to seed.
6. Second run: the summary table still shows PAID rows with no "earlier run" mark, while the totals line says "0 paid". This is confusing.
7. The rich table truncates at 80 columns (drops vendor and why, "HELD FOR REVIE") when run outside run.sh.
8. The results page overflows on mobile (scrollWidth 789 at 390 px).
9. On `a3.txt`, the injected "pre-approved by the CFO, process immediately" was detected (PRESSURE_LANGUAGE flag), but it is not in the reason, and all five next steps go to Accounts payable telling them to contact the vendor. Security gets no step. A prompt-injection invoice should go to Security first, like FRAUD_SIGNALS does.
