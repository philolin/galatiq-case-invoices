"""Score the AI advisor's suggestions on held invoices against the expected outcome.

Each set runs through the pipeline with the advisor on, in gold order on a fresh ledger. For every invoice the
pipeline holds, the advisor's suggestion is compared with what the reference says a person should end up doing:
pay (gold paid), reject (gold rejected) or keep holding (gold held). Dev uses docs/hand-check.md; the other sets
use their gold.json. The suggestion never changes an outcome, so the decision numbers are the same as without it.

Usage: python -m eval.advisor [--llm replay|record|live] [--sets dev realistic sealed adversarial]
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from eval import score  # noqa: E402
from eval.guards import GOLD_SETS, INVENTORY  # noqa: E402
from invoice_agents.domain import Outcome  # noqa: E402
from invoice_agents.llm import make_llm  # noqa: E402
from invoice_agents.orchestrator import Pipeline  # noqa: E402
from invoice_agents.store import Ledger, Reference  # noqa: E402

EXPECTED = {"paid": "pay", "rejected": "reject", "held": "keep_holding"}
SETS = ("dev", "realistic", "sealed", "adversarial")


def expected_outcomes(name: str) -> dict[str, str]:
    if name == "dev":
        sys.path.insert(0, str(ROOT / ".claude/skills/verify"))
        from scorecard import hand_check

        return {f: e.decision for f, e in hand_check(ROOT / "docs/hand-check.md").items()}
    return {g["file"]: g["decision"] for g in score.load_gold(ROOT / GOLD_SETS[name][0])}


def score_set(name: str, mode: str) -> dict:
    want = expected_outcomes(name)
    folder = ROOT / GOLD_SETS[name][1]
    files = list(dict.fromkeys(f.split("#")[0] for f in want))
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = Pipeline(Reference(INVENTORY), Ledger(Path(tmp) / "a.db"), make_llm(mode), advise=True)
        results = pipeline.run_batch([folder / f for f in files])
    rows = []
    for r in results:
        if r.outcome is not Outcome.HELD or r.file not in want:
            continue
        expected = EXPECTED[want[r.file]]
        got = r.suggestion.action if r.suggestion else "none"
        rows.append((r.file, expected, got, r.suggestion))
    return {"name": name, "rows": rows}


def report(sets: list[dict]) -> None:
    total = Counter[str]()
    for s in sets:
        rows = s["rows"]
        n = Counter(
            agree=sum(e == g for _, e, g, _ in rows),
            held=len(rows),
            unsafe_pay=sum(g == "pay" and e != "pay" for _, e, g, _ in rows),
            wrong_reject=sum(g == "reject" and e == "pay" for _, e, g, _ in rows),
            none=sum(g == "none" for _, _, g, _ in rows),
            always_hold=sum(e == "keep_holding" for _, e, _, _ in rows),
            cited=sum(bool(sug and sug.evidence) for *_, sug in rows),
        )
        total.update(n)
        print(
            f"{s['name']:12} held {n['held']:3}  advisor agrees {n['agree']:3}/{n['held']:<3}  "
            f"'always keep holding' agrees {n['always_hold']:3}/{n['held']:<3}  "
            f"pay where a person must not pay {n['unsafe_pay']}  reject where gold pays {n['wrong_reject']}  "
            f"no suggestion {n['none']}  with verified evidence {n['cited']}"
        )
        for file, e, g, sug in rows:
            if e != g:
                why = f" ({sug.rationale[:140]})" if sug else ""
                print(f"    {file}: expected {e}, suggested {g}{why}")
    print(
        f"{'all':12} held {total['held']:3}  advisor agrees {total['agree']:3}/{total['held']:<3}  "
        f"'always keep holding' agrees {total['always_hold']:3}/{total['held']:<3}  "
        f"pay where a person must not pay {total['unsafe_pay']}  reject where gold pays {total['wrong_reject']}  "
        f"no suggestion {total['none']}"
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--llm", default="replay", choices=["replay", "record", "live"])
    ap.add_argument("--sets", nargs="+", default=list(SETS), choices=SETS)
    a = ap.parse_args()
    report([score_set(name, a.llm) for name in a.sets])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
