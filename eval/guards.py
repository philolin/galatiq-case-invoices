"""Regression guards: what works today must keep working. Exits 1 and names the guard on any regression.

  python -m eval.guards              check every guard against eval/guards-baseline.json
  python -m eval.guards --only dev   run one guard (dev, gold, llm, offline, runtime, money, traps, chaos)
  python -m eval.guards --ratchet    after an improvement: raise the baseline to today's numbers (never lowers it)

Guards:
  dev      every dev invoice gets the decision and exactly the flags in docs/hand-check.md; paid count and total match
  gold     on dev, eval/heldout and eval/heldout2: 0 wrong payments, and decisions, fields, tiers and flag hits
           no lower (flag false alarms no higher) than the baseline
  llm      replay of the recorded LLM responses on dev, eval/realistic and eval/sealed: fields and decisions no lower,
           0 wrong payments, requests and misses no more
  offline  the default CLI run opens no network connection and makes no LLM call
  runtime  deciding 118 invoices takes no longer than 1.5x the baseline, measured against a fixed CPU workload
  money    the dev folder run twice, and a renamed copy, sends exactly one transfer per paid invoice
  traps    every trap in eval/traps.py (seeds 4721 and 90210, blind layouts included) gets its intended decision
  chaos    eval/chaos.py: bank faults and a killed process never pay twice, on dev and on eval/heldout2
  advisor  replay of the recorded advisor answers (eval/advisor.py): every held invoice gets a suggestion, and none
           suggests paying one a person must not pay
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from eval import score  # noqa: E402
from eval.traps import build_folder  # noqa: E402
from invoice_agents.llm import CASSETTE_DIR, Cassette  # noqa: E402
from invoice_agents.orchestrator import Pipeline  # noqa: E402
from invoice_agents.store import Ledger, Reference  # noqa: E402

BASELINE = ROOT / "eval" / "guards-baseline.json"
INVENTORY = ROOT / "inventory.db"
GOLD_SETS = {
    "dev": ("eval/gold.json", "data/invoices"),
    "heldout": ("eval/heldout/gold.json", "eval/heldout/invoices"),
    "heldout2": ("eval/heldout2/gold.json", "eval/heldout2/invoices"),
    "realistic": ("eval/realistic/gold.json", "eval/realistic/invoices"),
    "sealed": ("eval/sealed/gold.json", "eval/sealed/invoices"),
    "adversarial": ("eval/adversarial/gold.json", "eval/adversarial/invoices"),
    "attack2": ("eval/attack2/gold.json", "eval/attack2/invoices"),
    "attack3": ("eval/attack3/gold.json", "eval/attack3/invoices"),
}
FLAGLESS = {"realistic", "sealed"}  # gold written without our flag codes
LLM_SETS = ("dev", "realistic", "sealed")  # the sets with recorded LLM responses in fixtures/llm
TRAP_SEEDS = (4721, 90210)
# Higher is better for these numbers; every other number in a gold row must not rise.
HIGHER = {"decisions", "fields", "tiers", "flag_tp"}


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, str, bool]] = []

    def check(self, guard: str, what: str, baseline, now, ok: bool) -> None:
        self.rows.append((guard, what, str(baseline), str(now), ok))

    def print(self) -> int:
        cells = [r[:4] for r in self.rows] + [("guard", "check", "baseline", "now")]
        w = [max(len(r[i]) for r in cells) for i in range(4)]
        print(f"{'guard':{w[0]}}  {'check':{w[1]}}  {'baseline':>{w[2]}}  {'now':>{w[3]}}  result")
        for g, c, b, n, ok in self.rows:
            print(f"{g:{w[0]}}  {c:{w[1]}}  {b:>{w[2]}}  {n:>{w[3]}}  {'ok' if ok else 'FAIL'}")
        bad = [r for r in self.rows if not r[4]]
        print(
            f"\n{len(self.rows) - len(bad)}/{len(self.rows)} checks pass"
            + (": REGRESSION in " + ", ".join(sorted({r[0] for r in bad})) if bad else "")
        )
        return 1 if bad else 0


def _batch(folder: Path, files: list[str], llm=None):
    with tempfile.TemporaryDirectory() as tmp:
        return Pipeline(Reference(INVENTORY), Ledger(Path(tmp) / "g.db"), llm).run_batch([folder / f for f in files])


def guard_dev(rep: Report, base: dict) -> None:
    sys.path.insert(0, str(ROOT / ".claude/skills/verify"))
    from scorecard import hand_check

    expected = hand_check(ROOT / "docs/hand-check.md")
    results = {r.file: r for r in _batch(ROOT / "data/invoices", sorted(expected))}
    decisions = sum(results[f].outcome.value == e.decision for f, e in expected.items())
    flags = sum({fl.code for fl in results[f].flags} == e.flags for f, e in expected.items())
    counts = Counter(r.outcome.value for r in results.values())
    paid = sum((r.invoice.total for r in results.values() if r.outcome.value == "paid"), Decimal(0))
    rep.check(
        "dev",
        "decisions match docs/hand-check.md",
        "20/20",
        f"{decisions}/{len(expected)}",
        decisions == len(expected) == 20,
    )
    rep.check("dev", "flags match docs/hand-check.md", "20/20", f"{flags}/{len(expected)}", flags == len(expected))
    want = base["dev_counts"]
    now = {k: counts.get(k, 0) for k in want}
    rep.check(
        "dev",
        "paid / held / rejected",
        "/".join(map(str, want.values())),
        "/".join(map(str, now.values())),
        now == want,
    )
    rep.check(
        "dev",
        "total paid",
        f"${base['dev_paid_total']}",
        f"${paid:,.2f}".replace(",", ""),
        paid == Decimal(base["dev_paid_total"]),
    )


def _gold_numbers(s: dict) -> dict:
    return {
        "decisions": s["decision"]["correct"],
        "fields": s["field_accuracy"]["correct"],
        "tiers": s["tier"]["correct"],
        "flag_tp": s["flags_micro"]["tp"],
        "flag_fp": s["flags_micro"]["fp"],
        "wrong_payments": len(s["unsafe_payments"]),
    }


def guard_gold(rep: Report, base: dict) -> None:
    for name, (gold, inv) in GOLD_SETS.items():
        s, _ = score.run(ROOT / gold, ROOT / inv, "off", INVENTORY)
        now, was = _gold_numbers(s), base["gold"][name]
        rep.check("gold", f"{name} wrong payments", 0, now["wrong_payments"], now["wrong_payments"] == 0)
        # The blind writer's gold lists no flags, so flag counts there say nothing; decisions and fields still count.
        flags = () if name in FLAGLESS else ("flag_tp", "flag_fp")
        for k in ("decisions", "fields", "tiers", *flags):
            ok = now[k] >= was[k] if k in HIGHER else now[k] <= was[k]
            rep.check("gold", f"{name} {k} ({'no lower' if k in HIGHER else 'no higher'})", was[k], now[k], ok)


def replay_numbers(name: str) -> dict:
    """Score one set with the recorded LLM responses: fields, decisions, wrong payments, requests, misses."""
    llm = Cassette(CASSETTE_DIR)
    gold_path, folder = GOLD_SETS[name]
    gold = score.load_gold(ROOT / gold_path)
    results = _batch(ROOT / folder, list(dict.fromkeys(g["file"].split("#")[0] for g in gold)), llm)
    s = score.score(gold, results)
    return {
        "fields": s["field_accuracy"]["correct"],
        "fields_total": s["field_accuracy"]["total"],
        "decisions": s["decision"]["correct"],
        "wrong_payments": len(s["unsafe_payments"]),
        "requests": llm.hits + len(llm.misses),
        "misses": len(llm.misses),
    }


def guard_llm(rep: Report, base: dict) -> None:
    for name in LLM_SETS:
        now, was = replay_numbers(name), base["llm_replay"][name]
        tot = now["fields_total"]
        rep.check(
            "llm",
            f"{name} replay fields (no lower)",
            f"{was['fields']}/{tot}",
            f"{now['fields']}/{tot}",
            now["fields"] >= was["fields"],
        )
        rep.check(
            "llm",
            f"{name} replay decisions (no lower)",
            was["decisions"],
            now["decisions"],
            now["decisions"] >= was["decisions"],
        )
        rep.check("llm", f"{name} replay wrong payments", 0, now["wrong_payments"], now["wrong_payments"] == 0)
        rep.check(
            "llm",
            f"{name} replay requests (no more)",
            was["requests"],
            now["requests"],
            now["requests"] <= was["requests"],
        )
        rep.check(
            "llm", f"{name} replay misses (no more)", was["misses"], now["misses"], now["misses"] <= was["misses"]
        )


def guard_offline(rep: Report, base: dict) -> None:
    import main

    attempts: list = []

    def refuse(self, addr):
        attempts.append(addr)
        raise OSError("guards: network blocked")

    with (
        mock.patch.object(socket.socket, "connect", refuse),
        tempfile.TemporaryDirectory() as tmp,
        open(Path(tmp) / "out.txt", "w") as out,
    ):
        stdout, sys.stdout = sys.stdout, out
        try:
            code = main.main(
                [
                    "--invoice_path",
                    str(ROOT / "data/invoices"),
                    "--state",
                    str(Path(tmp) / "s.db"),
                    "--summary-only",
                ]
            )
        finally:
            sys.stdout = stdout
        log = (Path(tmp) / "out.txt").read_text()
    rep.check("offline", "default run exits 0", 0, code, code == 0)
    rep.check("offline", "network connections attempted", 0, len(attempts), not attempts)
    rep.check("offline", "run log says LLM: off", "yes", "yes" if "LLM: off" in log else "no", "LLM: off" in log)


def _calibration() -> float:
    t = time.perf_counter()
    d: dict[int, int] = {}
    for i in range(400_000):
        d[i % 997] = d.get(i % 997, 0) + i
    return time.perf_counter() - t


def runtime_ratio() -> float:
    files = [g["file"].split("#")[0] for g in json.loads((ROOT / GOLD_SETS["heldout2"][0]).read_text())["invoices"]]
    files = list(dict.fromkeys(files))
    ratios = []
    for _ in range(5):
        cal = _calibration()
        t = time.perf_counter()
        _batch(ROOT / GOLD_SETS["heldout2"][1], files)
        ratios.append((time.perf_counter() - t) / cal)
    return round(statistics.median(ratios), 2)


def guard_runtime(rep: Report, base: dict) -> None:
    now, was = runtime_ratio(), base["runtime_ratio"]
    rep.check("runtime", "118 invoices / CPU unit, median of 5 (<= 1.5x)", was, now, now <= was * 1.5)


def _transfers(db: Path) -> int:
    return sqlite3.connect(db).execute("SELECT count(*) FROM bank_transfers").fetchone()[0]


def guard_money(rep: Report, base: dict) -> None:
    folder = ROOT / "data/invoices"
    files = sorted(p.name for p in folder.iterdir() if p.is_file())
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "m.db"
        pipe = Pipeline(Reference(INVENTORY), Ledger(db))
        paid = sum(r.outcome.value == "paid" for r in pipe.run_batch([folder / f for f in files]))
        first = _transfers(db)
        pipe.run_batch([folder / f for f in files])
        second = _transfers(db)
        copy = Path(tmp) / "copy_of_invoice_1001.txt"
        shutil.copy(folder / "invoice_1001.txt", copy)
        pipe.run_batch([copy])
        third = _transfers(db)
    rep.check("money", "transfers after one run = paid invoices", paid, first, first == paid)
    rep.check("money", "new transfers on a second run", 0, second - first, second == first)
    rep.check("money", "new transfers for a renamed copy", 0, third - second, third == second)


def guard_traps(rep: Report, base: dict) -> None:
    for seed in TRAP_SEEDS:
        with tempfile.TemporaryDirectory() as tmp:
            intents = build_folder(seed, Path(tmp), blind=True)
            folder = Path(tmp) / "invoices"
            results = {r.file: r for r in _batch(folder, sorted(p.name for p in folder.iterdir()))}
        wrong = [
            i["file"]
            for i in intents
            if i["decision"] != "paid"
            and getattr(results.get(i["file"]), "outcome", None)
            and results[i["file"]].outcome.value == "paid"
        ]
        right = sum(i["file"] in results and results[i["file"]].outcome.value == i["decision"] for i in intents)
        was = base["traps"][str(seed)]
        rep.check("traps", f"seed {seed} wrong payments", 0, len(wrong), not wrong)
        rep.check(
            "traps",
            f"seed {seed} decisions (no lower)",
            f"{was}/{len(intents)}",
            f"{right}/{len(intents)}",
            right >= was,
        )


def guard_chaos(rep: Report, base: dict) -> None:
    for folder, seed in (("data/invoices", 7), ("eval/heldout2/invoices", 11)):
        p = subprocess.run(
            [sys.executable, "-m", "eval.chaos", "--invoices", folder, "--seed", str(seed)],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        last = (p.stdout.strip().splitlines() or ["(no output)"])[-1]
        rep.check("chaos", f"{folder} seed {seed}", "OK", "OK" if p.returncode == 0 else last[:60], p.returncode == 0)


def guard_advisor(rep: Report, base: dict) -> None:
    from eval import advisor

    for name in advisor.SETS:
        rows = advisor.score_set(name, "replay")["rows"]
        none = sum(got == "none" for _, _, got, _ in rows)
        unsafe = sum(got == "pay" and want != "pay" for _, want, got, _ in rows)
        rep.check("advisor", f"{name} held invoices with no recorded suggestion", 0, none, none == 0)
        rep.check("advisor", f"{name} suggests paying one a person must not pay", 0, unsafe, unsafe == 0)


GUARDS = {
    "dev": guard_dev,
    "gold": guard_gold,
    "llm": guard_llm,
    "offline": guard_offline,
    "runtime": guard_runtime,
    "money": guard_money,
    "traps": guard_traps,
    "chaos": guard_chaos,
    "advisor": guard_advisor,
}


def measure() -> dict:
    """Today's numbers, in the baseline's shape."""
    out: dict = {"gold": {}, "traps": {}}
    for name, (gold, inv) in GOLD_SETS.items():
        out["gold"][name] = _gold_numbers(score.run(ROOT / gold, ROOT / inv, "off", INVENTORY)[0])
    out["llm_replay"] = {name: replay_numbers(name) for name in LLM_SETS}
    for seed in TRAP_SEEDS:
        with tempfile.TemporaryDirectory() as tmp:
            intents = build_folder(seed, Path(tmp), blind=True)
            folder = Path(tmp) / "invoices"
            res = {r.file: r.outcome.value for r in _batch(folder, sorted(p.name for p in folder.iterdir()))}
        out["traps"][str(seed)] = sum(res.get(i["file"]) == i["decision"] for i in intents)
    out["runtime_ratio"] = runtime_ratio()
    return out


def ratchet(base: dict) -> dict:
    """Raise each number to today's if today is better; never lower one."""
    now = measure()
    for name, row in now["gold"].items():
        for k, v in row.items():
            if k == "wrong_payments":
                continue
            b = base["gold"].setdefault(name, dict(row))[k]
            base["gold"][name][k] = max(b, v) if k in HIGHER else min(b, v)
    for name, n in now["llm_replay"].items():
        lr = base["llm_replay"].setdefault(name, dict(n))
        for k in ("fields", "decisions"):
            lr[k] = max(lr[k], n[k])
        for k in ("requests", "misses"):
            lr[k] = min(lr[k], n[k])
        lr["fields_total"], lr["wrong_payments"] = n["fields_total"], 0
    for seed, v in now["traps"].items():
        base["traps"][seed] = max(base["traps"].get(seed, 0), v)
    return base


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", choices=sorted(GUARDS), action="append")
    ap.add_argument("--ratchet", action="store_true", help="raise the baseline to today's better numbers, then check")
    ap.add_argument(
        "--record", action="store_true", help="write today's numbers as the first baseline (refuses if one exists)"
    )
    a = ap.parse_args(argv)
    if a.record:
        if BASELINE.exists():
            raise SystemExit(f"{BASELINE.relative_to(ROOT)} exists; use --ratchet, which never lowers a number")
        base = {"dev_counts": {"paid": 4, "held": 10, "rejected": 6}, "dev_paid_total": "17250.00", **measure()}
        BASELINE.write_text(json.dumps(base, indent=2) + "\n")
    base = json.loads(BASELINE.read_text())
    if a.ratchet:
        base = ratchet(base)
        BASELINE.write_text(json.dumps(base, indent=2) + "\n")
    rep = Report()
    for name in a.only or GUARDS:
        GUARDS[name](rep, base)
    return rep.print()


if __name__ == "__main__":
    raise SystemExit(main())
