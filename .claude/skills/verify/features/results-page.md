# Results page

`var/dashboard.html` shows three tiles (held, rejected, paid) and one card per invoice file. Each card says the
decision, the money (paid with amount and transfer, or not paid), why, and the next step with the team that takes it.

## Sub-features

- `page-tiles` the three counts match the run.
- `page-card` one card per file, with badge, money, reason, next step and team.
- `page-details` the details fold shows what was read, the checks that raised something, the approval, and the audit trail.

## How to get to it (user POV)

- `./run.sh` opens it in the default browser; `NO_OPEN=1` skips that and prints the path.
- `python dashboard.py` rewrites it from the ledger.

## Driving it with scorecard.py

Preconditions: `./run.sh` has run in the clone.

- **Tiles.** `[data-testid=tile-held] .n` reads `9`, rejected `6`, paid `5` for the sample folder.
- **Card.** `.inv[data-file='invoice_1015.csv']` has badge `Paid` and money starting `Paid $6,500.00`.
- **Next step.** `[data-testid=next] .who` on `invoice_1005.json` reads `Purchasing`.
- **Details.** Click the card's `summary`; `[data-rule=QTY_EXCEEDS_STOCK]` becomes visible on `invoice_1005.json`.

## Gotchas

- The page shows only the latest run's files (`var/last_batch.json`). Running another folder hides the sample cards.
- A duplicate copy uses a compact card (`section.inv.copy`), not `article.inv`; select by `.inv[data-file]`.
