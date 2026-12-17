---
name: verify
description: Prove the Acme invoice pipeline works the way a client sees it. Clones the repo, runs ./run.sh offline twice, drives the results page (var/dashboard.html) in Chromium, and prints one scorecard against docs/hand-check.md (dev score, flags per invoice, flags per invoice, wrong payments, duplicate payments, crashed files, per-invoice page checks), appending a row to docs/evidence/verify-scores.tsv. Use before and after any change to the pipeline, the policy, or the results page, and to tell whether a change made things better or worse.
---

# Verify the invoice pipeline

The surface a client touches is `./run.sh` (a terminal summary) and the static results page it writes,
`var/dashboard.html`. There is no server. One script drives both and scores them.

## Launch

```bash
export CHROMIUM_PATH=/opt/pw-browsers/chromium-1243/chrome-linux64/chrome   # cloud container; omit where `playwright install chromium` ran
python .claude/skills/verify/scorecard.py --note "what changed"
```

The script needs a Python with `requirements-dev.txt` installed (Playwright). It:

1. Snapshots the working tree with `git stash create` (HEAD plus uncommitted changes to tracked files; untracked files are not included) and clones that commit into a temp folder. `--ref <commit>` verifies a commit instead.
2. Downloads the app's wheels into `/tmp/verify-wheelhouse` if they are missing. This is the only online step.
3. Runs `./run.sh` twice inside `scripts/offline.sh` (a network namespace with no route out; needs passwordless sudo), with pip limited to the wheel folder. `--online` skips the namespace when sudo is missing; the scorecard then says `offline NO`.
4. Reads the ledger the run wrote (`var/ap_state.db`) and opens `var/dashboard.html` in Chromium, blocking every non-file request.

Ready means `./run.sh` exited 0 and wrote `var/dashboard.html`; the scorecard reports either failure as a problem.
A full run takes about 10 seconds after the first wheel download.

## Doctor

Run before trusting a scorecard that looks wrong:

```bash
scripts/offline.sh python -c "import socket; socket.create_connection(('pypi.org', 443), timeout=5)"   # must fail: no route out
python -c "import playwright"                                                                          # the scorecard's Python has Playwright
git -C . stash create                                                                                  # prints a commit when local changes will be included
```

## Drive

The scorecard does the driving. What it checks, and where the expected value comes from:

| Line | Expected | Actual |
|---|---|---|
| dev score | Decision column of the table in `docs/hand-check.md` | `runs.outcome` in the clone's ledger |
| flags | Flags column of the same table: every check the invoice must raise, no more | the flag codes in `runs.result_json` |
| wrong payments | hand check: paid, and the amount in its total column | `bank_transfers` joined to the file that sent each |
| duplicate pays | no new transfer | transfers after run 2 minus after run 1 |
| crashed files | every file in `data/invoices` has a decision and no `error` | `runs` rows and `result_json.error` |
| UI | one card per file; badge, money line, reason, next step and team; pipeline steps | the page, by `data-file`, `data-testid` and `data-step` handles |
| gold | `eval/gold.json` decisions and flags equal the hand check | so the CI scorer and this card cannot drift apart |

Page handles (stable, used by `e2e/` too): `.inv[data-file='<file>']` is one card; inside it
`[data-testid=decision]`, `[data-testid=money]`, `[data-testid=reason]`, `[data-testid=next] .who`,
`[data-testid=pipeline] [data-step=read|extract|validate|approve|pay][data-state=done|stopped|not_reached]`,
`[data-testid=step-why]` on the stopped step, and `[data-testid=who-next]`. Tiles: `[data-testid=tile-paid|held|rejected] .n`.

The pipeline check works out the stopped step from the ledger's audit trail on its own (an unreadable ingest is
`read`, the `policy:gate` actor is `validate`, an approver verdict is `approve`, a payment event is `pay`) and
compares it with the page, so a page that draws the wrong step fails.

To check one feature by hand, see [`features/README.md`](features/README.md).

## Evidence

Each run writes `var/verify/<UTC time>/` in this checkout (git-ignored):
`scorecard.txt`, `run1.txt` and `run2.txt` (the two `./run.sh` transcripts with exit codes), `network.txt`,
`ap_state.db` (the ledger), `dashboard.html` (the page), and `shots/` (the full page plus one PNG per invoice card).
Every problem names the file, the check, expected, actual, and the evidence file inside that folder.

It appends one row to `docs/evidence/verify-scores.tsv` (`--scores` to change it) and prints the trend against
the previous row: `better` or `WORSE` per number. Commit the row when the change is committed, so the next run
compares with it. Use `--scores /tmp/x.tsv` for throwaway runs that should not enter the history.

Proof standard: the clone is fresh, the run is the client's command, and money is read from the mock bank's
table, not from what the page says. Exit code 0 means no problems at all.

## Cleanup

The script deletes its temp clone in a `finally` block. It starts no server and leaves no process. Old evidence
folders are safe to delete: `rm -rf var/verify/<time>`. Never delete `docs/evidence/verify-scores.tsv`.

## Hill-climbing

1. Run the scorecard on the base commit with `--note baseline`.
2. Make one change. Run it again with `--note "<the change>"`.
3. Read the trend line. Any `WORSE` number, or any wrong or duplicate payment, means back the change out.
4. Do not edit `docs/hand-check.md` or `eval/gold.json` to make a number go up. A disagreement with the gold goes
   to the owner with the evidence.
