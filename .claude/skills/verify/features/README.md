# Invoice pipeline verification map

What a client does with this system, and how to prove each part works. `scorecard.py` drives all of it in one run;
these files say how to check one feature by hand and what proves it.

## Baseline preconditions

- A fresh clone (the scorecard makes one), so `var/` holds no ledger from earlier runs.
- `scripts/offline.sh` works (passwordless sudo) and a wheel folder exists for `PIP_FIND_LINKS`.
- No `XAI_API_KEY` or `GEMINI_API_KEY` in the environment: the default run makes no LLM call.

## Proof

- Money comes from `bank_transfers` in `var/ap_state.db`, never from the page alone.
- A page claim comes from a screenshot of that card plus the ledger row for that file.
- Expected answers come from `docs/hand-check.md`. Never edit it to make a check pass.

## Features

- [Run the batch](./run-batch.md): `./run.sh` decides every file, offline, and a second run pays nothing new.
- [Results page](./results-page.md): one card per invoice with decision, money, why, and next step with the team.
- [Pipeline view](./pipeline-view.md): each card's five steps, where it stopped and why, and who acts next.
