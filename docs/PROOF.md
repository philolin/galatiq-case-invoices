# Proof

Every number in the README links here or to a saved command output in `docs/evidence/`. `scripts/evidence.sh` reruns
each command on the current commit, offline, and writes its output with the command, commit, time and exit code.

## Results by invoice set

| Set | Who wrote the answers | Result | Output |
|---|---|---|---|
| 20 sample invoices (`data/invoices`) | hand check before any code ([docs/hand-check.md](hand-check.md)) | 20/20 decisions, 20/20 flags, 0 wrong payments | [dev-score](evidence/dev-score.txt) |
| 12 realistic invoices (`eval/realistic`) | a separate writer who never saw the parser | rules only 12/12; with recorded Gemini responses 12/12; 0 wrong payments. Before this round: 5/12 | [rules](evidence/realistic-score.txt), [LLM](evidence/realistic-llm.txt) |
| 24 sealed realistic invoices (`eval/sealed`) | the same writer, kept out of the repo until scored once | first score: rules only 13/24, with Gemini 15/24, 0 wrong payments. The base branch scores 11/24. Today: rules only 13/24, with recorded Gemini responses 17/24, 0 wrong payments | first: [rules](evidence/sealed-first-score-rules.txt), [LLM](evidence/sealed-first-score-llm.txt); now: [rules](evidence/sealed-score.txt), [LLM](evidence/sealed-llm.txt) |
| 28 attack invoices (`eval/adversarial`) | the after-grader, who wrote them to break the pipeline | the commit they were written against paid 12 that the answers hold; now 28/28 rules only and with recorded Gemini responses, 0 wrong payments | [rules](evidence/adversarial-score.txt), [LLM](evidence/adversarial-llm.txt) |
| 24 attack invoices, second round (`eval/attack2`) | the second blind grader | first score 13/24 with 9 wrong payments (receipts, a factoring notice, "Widgets LLC", another customer, a JSON account holder, Canadian dollars, a reworded instruction, a split-line resubmission); now 24/24, 0 wrong payments, rules only and with recorded Gemini responses | [first](evidence/attack2-first-score.txt), [now](evidence/attack2-after-score.txt) |
| 23 attack invoices, third round (`eval/attack3`) | the third blind grader | first score 20/23 with 2 wrong payments (a reminder renumbered INV-1001-R 58 days after INV-1001 was paid; a debt "payable only to" a factor); now 23/23, 0 wrong payments | [first](evidence/attack3-first-score.txt), [now](evidence/attack3-score.txt) |
| Trap seed 7023, 118 invoices | the generator's intent file | first score 118/118, 0 wrong payments | [first](evidence/fresh-seed-7023-first-score.txt) |
| Trap seed 32814, 118 invoices | the generator's intent file | first score 117/118, 0 wrong payments (one over-hold: a CSV discount-percent column read as dollars, same as before this round) | [first](evidence/fresh-seed-32814-first-score.txt) |
| Trap seed 60606, 118 invoices | the generator's intent file | first score 117/118 with 1 wrong payment (a JSON `payee` key never read; the base branch pays it too); 118/118 after the fix, no longer blind | [first](evidence/fresh-seed-60606-first-score.txt), [after](evidence/fresh-seed-60606-after-fix.txt) |
| Trap seed 4721, 118 invoices (`eval/heldout2`) | hand-written before the first score | first score 106/118, now 118/118 (no longer blind) | [first](evidence/heldout2-first-score.txt), [now](evidence/heldout2-score.txt) |
| Layout mutations seed 31337, 59 invoices (`eval/heldout`) | generator | 54/59 when blind, now 59/59 | [now](evidence/heldout-score.txt) |

A wrong payment is a payment the answers do not make, or the wrong amount. A miss that holds a payable invoice costs
a person a look; a wrong payment costs money, so the guards treat any wrong payment as a failure.

## Regression guards

`python -m eval.guards` checks 76 numbers against [eval/guards-baseline.json](../eval/guards-baseline.json), recorded
before this round changed any code, and fails CI on any one that gets worse ([output](evidence/guards.txt)):
the hand check on the samples, every set above, the recorded LLM responses (accuracy, requests, misses), no network on
the default run, runtime against a fixed CPU workload, a rerun and a renamed copy sending no second transfer, two trap
seeds, and two chaos runs, plus 8 fixed checks on the advisor's recorded answers (every held invoice gets one; none suggests a payment a person must not make). `--ratchet` raises a number after an improvement and never lowers one.

`python scripts/plant_regressions.py` plants seven mistakes in a throwaway copy and shows a guard catch each one
([output](evidence/guards-planted.txt)). The verify scorecard with `--fail-if-worse` catches a planted stock mistake
([output](evidence/verify-planted-guard.txt)).

## Money safety

| What | Result | Output |
|---|---|---|
| Bank declines, lost bank answers, process killed mid-payment, rerun until decided | every money invariant held | [chaos](evidence/chaos.txt) |
| `./run.sh` twice on a fresh clone | same 4 transfers before and after | [second run](evidence/second-run.txt), [ledger](evidence/ledger.txt) |
| Every decision re-derived from its audit trail | 20/20 | [replay-all](evidence/replay-all.txt) |
| Resolving a held invoice twice, or after a rerun | one transfer | `tests/test_resolve.py`, `tests/test_review_server.py` |

## The results page

| What | Result | Output |
|---|---|---|
| Verify scorecard: fresh clone, `./run.sh` twice offline, every card checked in Chromium against the hand check | dev 20/20, flags 20/20, 0 wrong or duplicate payments, 20/20 cards | [latest](evidence/verify.txt), [history](evidence/verify-scores.tsv) |
| A model told to read the page as a new AP clerk (gemini-3.5-flash; a smoke test, not people) | decision and team right 20/20 before and after; a control to record the outcome on 0 of 10 held invoices before, 10 of 10 on the review page after | [before](evidence/reader-before.txt), [after](evidence/reader-after.txt) |
| End to end in Chromium, one case per check and per edge case | see file | [e2e](evidence/e2e.txt) |

## Code

| What | Output |
|---|---|
| ruff, ruff format, mypy | [lint](evidence/lint.txt) |
| Unit and integration tests | [unit-tests](evidence/unit-tests.txt) |
| Recorded Gemini responses on the samples | [llm-replay](evidence/llm-replay.txt) |
| A fresh clone run with no network route and pip limited to a local wheel folder | [offline-run](evidence/offline-run.txt) |

## The grades

A reviewer that did not write the code graded the repo against the brief's seven criteria before this round
([grade-before.md](evidence/grade-before.md)) and after it ([grade-after.md](evidence/grade-after.md)).
