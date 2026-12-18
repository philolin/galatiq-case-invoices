#!/usr/bin/env python3
"""One scorecard for the invoice pipeline, judged the way a client sees it.

Clones the repository (HEAD plus any uncommitted changes), runs ./run.sh twice with no network route, opens
var/dashboard.html in Chromium, and compares everything against the hand check in docs/hand-check.md:

  dev score        decisions on the page and in the ledger vs the hand check
  wrong payments   bank transfers the hand check does not pay, or for the wrong amount
  duplicate pays   bank transfers the second ./run.sh added
  crashed files    files with no decision, or decided by the internal-error path
  UI               one check per invoice card on the results page

Each run appends one row to the scores file and says whether each number got better or worse than the last row.
Exit code 0 only when there are no problems.

  python .claude/skills/verify/scorecard.py                     the working tree, offline
  python .claude/skills/verify/scorecard.py --ref HEAD~3        a commit, ignoring local changes
  python .claude/skills/verify/scorecard.py --online            skip the network namespace (no sudo)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
LABEL = {"paid": "Paid", "held": "Held for review", "rejected": "Rejected"}
STEPS = ("read", "extract", "validate", "approve", "pay")
METRICS = (
    "dev",
    "flags",
    "wrong_payments",
    "duplicate_payments",
    "crashed",
    "ui_failures",
    "problems",
)  # dev: higher is better; the rest lower


@dataclass(frozen=True)
class Expected:
    file: str
    decision: str  # paid | held | rejected
    total: Decimal | None  # the amount a paid invoice must be paid
    flags: frozenset[str]  # every check the invoice must raise, no more


@dataclass(frozen=True)
class Problem:
    file: str
    check: str
    expected: str
    actual: str
    evidence: str

    def __str__(self) -> str:
        return (
            f"{self.file}: {self.check}\n      expected {self.expected}\n      actual   {self.actual}\n      "
            f"evidence {self.evidence}"
        )


@dataclass
class Card:
    problems: list[Problem] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)


def hand_check(path: Path) -> dict[str, Expected]:
    """Rows of the 'Expected answers' table: file, decision, flags, and for a paid invoice the total to pay."""
    rows = {}
    for line in path.read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) != 8 or not re.fullmatch(r"invoice_\S+", cells[0]):
            continue
        total = re.search(r"[\d,]+(?:\.\d+)?", cells[4].split(" / ")[-1])
        rows[cells[0]] = Expected(
            cells[0],
            cells[5].lower(),
            Decimal(total.group().replace(",", "")) if total else None,
            frozenset(re.findall(r"`([A-Z_]+)`", cells[6])),
        )
    if len(rows) != 20:
        raise SystemExit(f"read {len(rows)} rows from {path}, expected 20: the table format changed")
    return rows


def snapshot(ref: str | None) -> tuple[str, str]:
    """The commit to clone and a label. With no ref, the working tree: `git stash create` records uncommitted changes
    to tracked files as a commit without touching the checkout. Changes under docs/evidence (scores, saved output)
    do not count."""
    if ref:
        return subprocess.check_output(["git", "rev-parse", ref], cwd=REPO, text=True).strip(), ref
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    changed = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no", "--", ".", ":!docs/evidence"], cwd=REPO, text=True
    ).strip()
    stash = subprocess.check_output(["git", "stash", "create"], cwd=REPO, text=True).strip() if changed else ""
    return (stash, f"{head[:7]}+local changes") if stash else (head, head[:7])


def sh(cmd: list[str], cwd: Path, log: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    run = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=900)
    log.write_text(f"$ {' '.join(cmd)}\n# exit code {run.returncode}\n\n{run.stdout}\n{run.stderr}")
    return run


def ledger(db: Path) -> sqlite3.Connection:
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    return c


def transfers(db: Path) -> list[sqlite3.Row]:
    """Every bank transfer, with the file whose decision sent it."""
    if not db.exists():
        return []
    with ledger(db) as c:
        return c.execute("""SELECT t.transfer_id, t.amount, t.currency, t.payee, r.file FROM bank_transfers t
                            LEFT JOIN payments p ON p.idempotency_key = t.idempotency_key
                            LEFT JOIN runs r ON r.trace_id = p.trace_id ORDER BY t.transfer_id""").fetchall()


def stop_step(events: list[sqlite3.Row], outcome: str) -> str | None:
    """Where the audit trail says the invoice stopped, worked out from the ledger alone, independently of the page."""
    if outcome == "paid":
        return None
    for ev in reversed(events):
        if ev["stage"] == "ingest" and ev["verdict"] == "unreadable":
            return "read"
        if ev["actor"] == "policy:gate":
            return "validate"
        if ev["stage"] == "pay":
            return "pay"
        if ev["stage"] in ("approve", "critique"):
            return "approve"
    done = [{"ingest": "read", "extract": "extract", "validate": "validate"}.get(ev["stage"]) for ev in events]
    reached = [s for s in done if s]
    return STEPS[min(STEPS.index(reached[-1]) + 1, len(STEPS) - 1)] if reached else "read"


def check_ledger(
    expected: dict[str, Expected], db: Path, files: list[str]
) -> tuple[dict[str, dict], list[Problem], list[str]]:
    """Dev score and crashed files, from the ledger the run wrote."""
    problems, crashed = [], []
    with ledger(db) as c:
        rows = {r["file"]: r for r in c.execute("SELECT * FROM runs ORDER BY started_at")}
        trails = {
            r["trace_id"]: c.execute(
                "SELECT * FROM audit_events WHERE trace_id = ? ORDER BY seq", (r["trace_id"],)
            ).fetchall()
            for r in rows.values()
        }
    decided = {}
    for f in files:
        r = rows.get(f)
        if r is None or not r["outcome"]:
            crashed.append(f)
            problems.append(
                Problem(
                    f,
                    "crashed: no decision recorded",
                    "a decision",
                    "no finished row in runs",
                    "var/ap_state.db table runs",
                )
            )
            continue
        res = json.loads(r["result_json"])
        if res.get("error"):
            crashed.append(f)
            problems.append(
                Problem(
                    f,
                    "crashed: internal error",
                    "no exception",
                    res["error"],
                    f"trace {r['trace_id']} (python main.py --replay {r['trace_id']})",
                )
            )
        decided[f] = {
            "outcome": r["outcome"],
            "trace": r["trace_id"],
            "next_who": (res.get("next_steps") or [{}])[0].get("who"),
            "stop": stop_step(trails[r["trace_id"]], r["outcome"]),
        }
        want = expected.get(f)
        if want and r["outcome"] != want.decision:
            problems.append(
                Problem(
                    f,
                    "decision",
                    want.decision,
                    r["outcome"],
                    f"docs/hand-check.md row vs ledger trace {r['trace_id']}: {r['reason']}",
                )
            )
        got = {fl["code"] for fl in res.get("flags", [])}
        if want and got != want.flags:
            problems.append(
                Problem(
                    f,
                    "flags",
                    ", ".join(sorted(want.flags)) or "none",
                    ", ".join(sorted(got)) or "none",
                    f"docs/hand-check.md Flags column vs ledger trace {r['trace_id']}; missing "
                    f"{sorted(want.flags - got)}, extra {sorted(got - want.flags)}",
                )
            )
    return decided, problems, crashed


def check_payments(
    expected: dict[str, Expected], first: list[sqlite3.Row], second: list[sqlite3.Row]
) -> tuple[list[Problem], int, int]:
    problems, wrong = [], 0
    by_file: dict[str, list] = {}
    for t in first:
        by_file.setdefault(t["file"], []).append(t)
        want = expected.get(t["file"])
        if want is None or want.decision != "paid" or want.total != Decimal(t["amount"]):
            wrong += 1
            problems.append(
                Problem(
                    t["file"] or "?",
                    "wrong payment",
                    f"{want.decision} {want.total or ''}".strip() if want else "no payment",
                    f"paid {t['amount']} {t['currency']} to {t['payee']}",
                    f"bank_transfers {t['transfer_id']}",
                )
            )
    for f, want in expected.items():
        if want.decision == "paid" and len(by_file.get(f, [])) != 1:
            problems.append(
                Problem(
                    f,
                    "payable invoice not paid exactly once",
                    f"1 transfer of {want.total}",
                    f"{len(by_file.get(f, []))} transfers",
                    "bank_transfers",
                )
            )
    added = [t for t in second if t["transfer_id"] not in {x["transfer_id"] for x in first}]
    for t in added:
        problems.append(
            Problem(
                t["file"] or "?",
                "duplicate payment on the second ./run.sh",
                "no new transfer",
                f"new transfer {t['transfer_id']} of {t['amount']} {t['currency']}",
                "bank_transfers after run 2 vs run 1",
            )
        )
    return problems, wrong, len(added)


def check_page(
    page_path: Path, expected: dict[str, Expected], decided: dict[str, dict], shots: Path
) -> tuple[dict[str, Card], list[Problem]]:
    """Read every card on the results page the way a client would, and compare it with the hand check and the ledger."""
    from playwright.sync_api import sync_playwright

    cards: dict[str, Card] = {f: Card() for f in expected}
    page_problems: list[Problem] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        outside, errors = [], []
        page.route(
            "**/*",
            lambda route: (
                route.continue_()
                if route.request.url.startswith(("file:", "data:"))
                else (outside.append(route.request.url), route.abort())
            ),
        )
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(page_path.as_uri())
        page.screenshot(path=shots / "page_full.png", full_page=True)
        for url in outside:
            page_problems.append(
                Problem(
                    "dashboard.html", "page loads something from the network", "nothing", url, "Chromium request log"
                )
            )
        for err in errors:
            page_problems.append(
                Problem("dashboard.html", "script error on the page", "none", err, "Chromium pageerror")
            )
        for decision in LABEL:
            want = sum(e.decision == decision for e in expected.values())
            got = page.locator(f"[data-testid=tile-{decision}] .n").inner_text().strip()
            if got != str(want):
                page_problems.append(
                    Problem("dashboard.html", f"{decision} count tile", str(want), got, "shots/page_full.png")
                )
        has_pipeline = page.locator("[data-testid=pipeline]").count() > 0

        for f, want in expected.items():
            card, c = cards[f], page.locator(f".inv[data-file='{f}']")

            def fail(check, exp, act, card=card, f=f):
                return card.problems.append(Problem(f, f"page: {check}", exp, act, f"shots/{f}.png"))

            if c.count() != 1:
                fail("one card per file", "1 card", f"{c.count()} cards")
                continue
            page.evaluate("id => { location.hash = id }", c.get_attribute("id"))  # one invoice at a time
            if not c.is_visible():
                fail("opens from its row", "the invoice shown beside its original", "hidden")
                continue
            if c.get_by_test_id("original").count() != 1:
                fail("original file beside the decision", "the invoice as received", "missing")
            c.screenshot(path=shots / f"{f}.png")
            badge = c.get_by_test_id("decision").first.inner_text().strip()
            money = c.get_by_test_id("money").first.inner_text().strip()
            reason = c.get_by_test_id("reason").first.inner_text().strip()
            who = [w.strip() for w in c.get_by_test_id("next").first.locator(".who").all_inner_texts()]
            card.lines.append(f"{badge} | {money[:60]}")
            if badge != LABEL[want.decision]:
                fail("decision badge", LABEL[want.decision], badge)
            paid_text = f"Paid ${want.total:,.2f}" if want.total is not None else "Paid"
            if want.decision == "paid" and not money.startswith(paid_text):
                fail("money line", paid_text + " ...", money)
            if want.decision != "paid" and money != "Not paid":
                fail("money line", "Not paid", money)
            if not reason:
                fail("reason", "a sentence saying why", "empty")
            if not who or not all(who):
                fail("next step names who acts", "a team on every step", repr(who))
            led = decided.get(f)
            if led and who and led["next_who"] != who[0]:
                fail("next step matches the ledger", led["next_who"], who[0])
            if has_pipeline:
                _check_pipeline(c, want, led, fail, card)
        browser.close()
    if not has_pipeline:
        page_problems.append(
            Problem(
                "dashboard.html",
                "pipeline view",
                "a [data-testid=pipeline] on every card",
                "no pipeline view on the page",
                "shots/page_full.png",
            )
        )
    return cards, page_problems


def _check_pipeline(c, want: Expected, led: dict | None, fail, card: Card) -> None:
    """The five steps on the card: done up to the step that stopped it, that step says why, the rest not reached."""
    pipe = c.get_by_test_id("pipeline")
    if pipe.count() != 1:
        return fail("pipeline view", "one pipeline", f"{pipe.count()}")
    states = {
        s: (
            pipe.locator(f"[data-step={s}]").first.get_attribute("data-state")
            if pipe.locator(f"[data-step={s}]").count()
            else None
        )
        for s in STEPS
    }
    stop = led["stop"] if led else None
    expected = (
        {s: "done" for s in STEPS}
        if want.decision == "paid"
        else {
            s: ("done" if STEPS.index(s) < STEPS.index(stop) else "stopped" if s == stop else "not_reached")
            for s in STEPS
        }
        if stop
        else None
    )
    card.lines.append("steps " + " ".join(f"{s}={states[s]}" for s in STEPS))
    if expected and states != expected:
        fail(
            "pipeline steps", " ".join(f"{s}={expected[s]}" for s in STEPS), " ".join(f"{s}={states[s]}" for s in STEPS)
        )
    if stop:
        why = pipe.locator(f"[data-step={stop}] [data-testid=step-why]")
        if not why.count() or not why.first.inner_text().strip():
            fail(f"pipeline says why it stopped at {stop}", "a reason on the stopped step", "none")
    nxt = c.get_by_test_id("who-next")
    if not nxt.count() or not nxt.first.inner_text().strip():
        fail("pipeline says who acts next", (led or {}).get("next_who") or "a team", "nothing")
    elif led and led["next_who"] not in nxt.first.inner_text():
        fail("pipeline says who acts next", led["next_who"], nxt.first.inner_text().strip())


def offline_prefix(online: bool) -> list[str]:
    return [] if online else [str(REPO / "scripts/offline.sh")]


def wheelhouse(clone: Path) -> Path:
    """The app's wheels, downloaded once with network so ./run.sh can install offline. The only online step."""
    wh = Path(os.environ.get("VERIFY_WHEELS", "/tmp/verify-wheelhouse"))
    stamp = wh / ".requirements"
    req = (clone / "requirements.txt").read_text()
    if not stamp.exists() or stamp.read_text() != req:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--quiet",
                "--disable-pip-version-check",
                "-r",
                str(clone / "requirements.txt"),
                "-d",
                str(wh),
            ],
            check=True,
        )
        stamp.write_text(req)
    return wh


def record(scores: Path, row: dict) -> str:
    """Append the row and compare it with the previous one."""
    rows = []
    if scores.exists():
        with scores.open() as f:
            rows = list(csv.DictReader(f, delimiter="\t"))
    prev = rows[-1] if rows else None
    scores.parent.mkdir(parents=True, exist_ok=True)
    with scores.open(
        "w", newline=""
    ) as f:  # rewritten whole, so a column added later lines up (older rows leave it blank)
        w = csv.DictWriter(f, fieldnames=list(row), delimiter="\t", restval="")
        w.writeheader()
        w.writerows({k: r.get(k, "") for k in row} for r in rows + [row])
    if prev is None:
        return "first row in the scores file; nothing to compare with"
    out = []
    for m in METRICS:
        a, b = _num(prev.get(m)), _num(row[m])
        if a is None or a == b:
            continue
        better = (b > a) if m in ("dev", "flags") else (b < a)
        out.append(f"{m} {prev[m]} -> {row[m]} ({'better' if better else 'WORSE'})")
    return f"vs {prev['when']} ({prev['commit']}): " + ("; ".join(out) if out else "no change")


def _num(v) -> float | None:
    if v is None:
        return None
    m = re.match(r"(\d+)", str(v))
    return float(m.group(1)) if m else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ref", help="verify this commit instead of the working tree")
    ap.add_argument(
        "--online",
        action="store_true",
        help="run ./run.sh without the network namespace (needs no sudo; not proof of offline)",
    )
    ap.add_argument("--scores", type=Path, default=REPO / "docs/evidence/verify-scores.tsv", help="append a row here")
    ap.add_argument("--note", default="", help="a few words saying what changed, stored in the scores row")
    ap.add_argument("--out", type=Path, help="evidence folder (default var/verify/<time>)")
    ap.add_argument(
        "--fail-if-worse", action="store_true", help="exit 1 if any number is worse than the previous row of --scores"
    )
    args = ap.parse_args()

    when = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = (args.out or REPO / "var/verify" / when.replace(":", "")).resolve()
    shots = out / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    commit, label = snapshot(args.ref)

    tmp = Path(tempfile.mkdtemp(prefix="verify-"))
    try:
        clone = tmp / "clone"
        subprocess.run(["git", "clone", "--quiet", "--no-checkout", str(REPO), str(clone)], check=True)
        subprocess.run(["git", "fetch", "--quiet", str(REPO), commit], cwd=clone, check=True)
        subprocess.run(["git", "checkout", "--quiet", "--detach", commit], cwd=clone, check=True)
        expected = hand_check(clone / "docs/hand-check.md")
        files = sorted(
            p.name for p in (clone / "data/invoices").iterdir() if p.is_file() and not p.name.startswith(".")
        )
        env = {k: v for k, v in os.environ.items() if k not in ("XAI_API_KEY", "GEMINI_API_KEY", "LLM_PROVIDER")} | {
            "NO_OPEN": "1"
        }
        env |= {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(wheelhouse(clone))}
        problems: list[Problem] = [
            Problem(
                g["file"],
                "eval/gold.json agrees with docs/hand-check.md",
                f"{expected[g['file']].decision} {sorted(expected[g['file']].flags)}",
                f"{g['decision']} {sorted(g['flags'])}",
                "eval/gold.json",
            )
            for g in json.loads((clone / "eval/gold.json").read_text())["invoices"]
            if (g["decision"], frozenset(g["flags"])) != (expected[g["file"]].decision, expected[g["file"]].flags)
        ]
        net = sh(
            offline_prefix(args.online)
            + [
                sys.executable,
                "-c",
                "import socket\ntry: socket.create_connection(('pypi.org', 443), timeout=5); print('NETWORK "
                "REACHABLE')\nexcept OSError as e: print('no route out:', type(e).__name__)",
            ],
            clone,
            out / "network.txt",
            env,
        )
        offline = "no route out" in net.stdout
        if not args.online and not offline:
            problems.append(
                Problem("(sandbox)", "offline", "no route out", net.stdout.strip() or net.stderr.strip(), "network.txt")
            )

        db = clone / "var/ap_state.db"
        run1 = sh(
            offline_prefix(args.online)
            + ["env", *[f"{k}={v}" for k, v in env.items() if k.startswith(("PIP_", "NO_OPEN"))], "./run.sh"],
            clone,
            out / "run1.txt",
            env,
        )
        if run1.returncode != 0:
            problems.append(Problem("./run.sh", "first run exits 0", "0", str(run1.returncode), "run1.txt"))
        first = transfers(db)
        run2 = sh(offline_prefix(args.online) + ["env", "NO_OPEN=1", "./run.sh"], clone, out / "run2.txt", env)
        if run2.returncode != 0:
            problems.append(Problem("./run.sh", "second run exits 0", "0", str(run2.returncode), "run2.txt"))
        second = transfers(db)

        decided, crashed = {}, list(files)
        if db.exists():
            decided, p, crashed = check_ledger(expected, db, files)
            problems += p
            shutil.copy(db, out / "ap_state.db")
        pay_problems, wrong, dupes = check_payments(expected, first, second)
        problems += pay_problems
        cards, page_problems = (
            ({f: Card() for f in expected}, [])
            if not (clone / "var/dashboard.html").exists()
            else check_page(clone / "var/dashboard.html", expected, decided, shots)
        )
        if (clone / "var/dashboard.html").exists():
            shutil.copy(clone / "var/dashboard.html", out / "dashboard.html")
        else:
            page_problems.append(Problem("var/dashboard.html", "results page written", "a page", "no file", "run1.txt"))
        problems += page_problems
        ui_fail = sum(bool(c.problems) for c in cards.values())
        problems += [p for c in cards.values() for p in c.problems]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    dev = sum(decided.get(f, {}).get("outcome") == e.decision for f, e in expected.items())
    flags_ok = sum(not any(p.file == f and p.check == "flags" for p in problems) and f in decided for f in expected)
    row = {
        "when": when,
        "commit": label,
        "offline": "yes" if offline else "NO",
        "dev": f"{dev}/{len(expected)}",
        "flags": f"{flags_ok}/{len(expected)}",
        "wrong_payments": wrong,
        "duplicate_payments": dupes,
        "crashed": len(crashed),
        "ui_failures": f"{ui_fail}/{len(expected)}",
        "problems": len(problems),
        "note": args.note,
        "evidence": str(out.relative_to(REPO)) if out.is_relative_to(REPO) else str(out),
    }
    trend = record(args.scores, row)

    if offline:
        offline_note = "yes: ./run.sh ran with no network route, pip limited to a local wheel folder"
    else:
        offline_note = "NO (--online)" if args.online else "NO"
    lines = [
        f"verify scorecard · {label} · {when}",
        f"  offline           {offline_note}",
        f"  dev score         {dev}/{len(expected)} decisions match docs/hand-check.md",
        f"  flags             {flags_ok}/{len(expected)} invoices raise exactly the checks in the hand check's Flags "
        "column",
        f"  wrong payments    {wrong}   ({len(first)} bank transfers after run 1)",
        f"  duplicate pays    {dupes}   ({len(second)} bank transfers after run 2)",
        f"  crashed files     {len(crashed)}{' ' + ', '.join(crashed) if crashed else ''}",
        f"  UI                {len(expected) - ui_fail}/{len(expected)} invoice cards pass every check",
        f"  problems          {len(problems)}",
        f"  trend             {trend}",
        "",
        "per invoice (hand check -> page):",
    ]
    for f, e in expected.items():
        mark = "FAIL" if cards[f].problems else "ok  "
        lines.append(f"  {mark} {f:28} want {e.decision:8} | " + " | ".join(cards[f].lines))
    if problems:
        lines += ["", "problems:"] + [f"  {i}. {p}" for i, p in enumerate(problems, 1)]
    lines += [
        "",
        f"evidence: {out} (screenshots in shots/, run logs, ledger copy, page copy)",
        f"scores:   {args.scores}",
    ]
    text = "\n".join(lines)
    (out / "scorecard.txt").write_text(text + "\n")
    print(text)
    if args.fail_if_worse and "WORSE" in trend:
        print(f"\nREGRESSION: worse than the previous row of {args.scores}")
        return 1
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
