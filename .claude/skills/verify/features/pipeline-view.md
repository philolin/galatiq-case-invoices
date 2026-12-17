# Pipeline view

Each invoice card shows the five steps every invoice goes through (Read, Extract, Validate, Approve, Pay), how far
it got, the step that stopped it with the reason, and who acts next.

## Sub-features

- `pipe-steps` five steps per card, each done, stopped, or not reached.
- `pipe-stop` the stopped step carries the reason.
- `pipe-next` the card names who acts next (a team, or no one for a paid invoice).
- `pipe-overview` the top of the page shows how many invoices stopped at each step.

## How to get to it (user POV)

- Open the results page after `./run.sh`; every card shows its steps without clicking anything.

## Driving it with scorecard.py

Preconditions: `./run.sh` has run in the clone.

- **Paid.** On `invoice_1015.csv`, all five `[data-step]` have `data-state=done`, and `[data-testid=who-next]` says no one needs to act.
- **Held.** On `invoice_1005.json`, read, extract are `done`, validate is `stopped`, approve and pay are `not_reached`; `[data-step=validate] [data-testid=step-why]` mentions GadgetX stock; `who-next` names Purchasing.
- **Rejected.** On `invoice_1003.txt`, validate is `stopped` and `who-next` names Security.
- **Unreadable.** An empty `.txt` file stops at `read` (e2e case `edge_empty_file`).

## Gotchas

- The scorecard works out the stopped step from the audit trail, not from the page code. If the two disagree, the page is wrong or the trail mapping in `scorecard.py::stop_step` needs a new stage; read the trail with `python main.py --replay <trace>` before changing either.
