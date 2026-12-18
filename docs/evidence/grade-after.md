# After-grade

Three blind grades ran after the before-grade, each by a reviewer who did not write the code, on a fresh clone, README
first. Each wrote its own attack invoices; every wrong payment they caused was fixed with a general rule and the files
became a guarded eval set. Full grades: [round 1](grade-after-round1.md) (fdd02fc), [round 2](grade-after-round2.md)
(23359be), [round 3](grade-after-round3.md) (3d01774). Before-grade: [grade-before.md](grade-before.md).

| Criterion | Before | Round 1 | Round 2 | Round 3 |
|---|---|---|---|---|
| Functionality | 3 | 4 | 4 | 4 |
| Code quality | 3 | 4 | 4 | 4 |
| Agentic sophistication | 2 | 3 | 4 | 4 |
| Shipping mindset | 4 | 4 | 4 | 4 |
| Presentation | 3 | 4 | 4 | 4 |
| Above/Beyond | 4 | 5 | 5 | 5 |
| UI/UX | 3 | 4 | 4 | 4 |

Wrong payments the graders caused with their own files, rules only: round 1, 12 of 28; round 2, 9 of 24; round 3,
2 of 23. After the fixes each set scores full marks with 0 wrong payments ([adversarial](adversarial-score.txt),
[attack2](attack2-score.txt), [attack3](attack3-score.txt)). Fresh trap seeds scored once after each round: 60606
117/118 with 1 wrong payment (fixed), 32814 117/118 with 0, 7023 118/118 with 0.

No grade after round 3 was run, so the scores above are the last measured ones. The round 3 gaps were then worked:

| Round 3 gap | Done after the grade | Evidence |
|---|---|---|
| A reminder renumbered INV-1001-R, 58 days later, paid twice ($5,000) | A copy of a paid invoice is held at any gap; a paid number plus a suffix is a copy or revision; a reminder citing another invoice is not a bill | [attack3 first](attack3-first-score.txt), [after](attack3-score.txt) |
| "Payable only to" a factor, paid to the vendor ($2,000) | "Payable only/solely/directly to" and "remit all payments to" name a payee | same |
| A missing due date held the invoice without asking the LLM | One test decides both the hold and the LLM gap; side-by-side labels without colons are read | tests/test_renumbered_and_assigned.py |
| "asks for payment to $4." | An amount after a payee label is the amount asked, not a payee | same |
| "Pat" and "Pat." counted as two people | Names compared without punctuation, case or spaces | tests/test_two_people.py |
| Steps numbered 4, 6, 5; no dollar estimate | Fixed; one labelled assumption in the README | README.md |

## What still blocks a 5, and why it is not fixed

- **Functionality, Agentic sophistication: the default run uses no LLM, so text the rules have not seen can still be
  paid under $5,000.** Every grader found new wordings; each round's misses fell (12, 9, 2). The fix the graders name
  is one LLM read of every invoice that can only hold. It would add a call per invoice in LLM mode and change every
  recorded set, and the owner chose an offline default. Not done; the owner's call.
- **A vendor whose list currency differs from the invoice's stated currency** (TechParts lists EUR, an invoice states
  USD) is paid. The sealed set's answers pay exactly that case, so holding it would change an answer the owner has
  not ruled on. Not done; put to the owner.
- **Code quality: at the round 3 commit the guards failed one check, "sealed replay requests" 28 to 34.** Six
  recorded requests bought 2 more correct sealed decisions and 8 more correct fields; the owner raised the ceiling to
  34 and every guard now passes ([guards](guards.txt)). validation.py (about 1,000 lines) could split by check family;
  graders 2 and 3 called that churn without behaviour change.
- **Shipping and Presentation: the eval surface is wide and the README dense.** Cutting eval sets would drop guards
  that protect money; the README keeps one results table and sends proof to [PROOF.md](../PROOF.md).
- **UI/UX: the two-name rule records names, not logins.** Real identity needs accounts, out of scope for a local tool.
