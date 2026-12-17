# Run the batch

A client runs `./run.sh` once. Every file in `data/invoices` ends paid, held for review, or rejected, the mock bank
pays each payable invoice once, and running it again changes nothing.

## Sub-features

- `batch-decide` decides every file and exits 0.
- `batch-offline` installs from a local wheel folder and runs with no network route.
- `batch-rerun` a second run over the same folder sends no new transfer and records no new decision.

## How to get to it (user POV)

- `./run.sh` in the repository root (all of `data/invoices`).
- `./run.sh path/to/folder` for another folder.

## Driving it with scorecard.py

Preconditions: a fresh clone; a wheel folder at `$WHEELS`.

- **Decide.** `scripts/offline.sh env PIP_NO_INDEX=1 PIP_FIND_LINKS=$WHEELS NO_OPEN=1 ./run.sh`. Exit 0, and the last lines print `Results page: .../var/dashboard.html`.
- **Money.** `sqlite3 var/ap_state.db 'select count(*) from bank_transfers'` prints `5` for the sample folder.
- **Rerun.** `scripts/offline.sh env NO_OPEN=1 ./run.sh` again. The output says the files were already decided by an earlier run, and the transfer count is still `5`.

## Gotchas

- `scripts/offline.sh` drops every variable not passed through `env`, so `PIP_*` and `NO_OPEN` go after `env` inside it.
- `pip install -r requirements-dev.txt` upgrades Playwright past the cloud container's browser; set `CHROMIUM_PATH`.
- Deleting `var/` makes the next run decide everything again; that is a first run, not a rerun.
