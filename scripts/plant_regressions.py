"""Show that each regression guard fails on a planted mistake, then passes again without it.

  python scripts/plant_regressions.py [--only NAME]

Each plant edits a throwaway copy of the working tree, runs `python -m eval.guards --only <guard>` there, and
expects exit 1. The real tree is never touched. Prints the failing guard lines for every plant.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# name: (guards to run, [(file, old text, new text)], what the plant breaks)
PLANTS = {
    "stock-shortfall-paid": (
        ["dev", "gold", "traps"],
        [("invoice_agents/domain.py", "FlagCode.QTY_EXCEEDS_STOCK: S.REVIEW", "FlagCode.QTY_EXCEEDS_STOCK: S.INFO")],
        "a stock shortfall becomes a note, so short-shipped invoices get paid",
    ),
    "lost-llm-recording": (
        ["llm"],
        [("<delete>", "fixtures/llm/{first_extraction}", "")],
        "one recorded LLM extraction is deleted",
    ),
    "llm-on-by-default": (
        ["offline"],
        [("main.py", 'ap.add_argument("--llm", default="off"', 'ap.add_argument("--llm", default="auto"')],
        "the default run uses the LLM when recordings or a key exist",
    ),
    "slow-pipeline": (
        ["runtime"],
        [
            (
                "invoice_agents/orchestrator.py",
                "        earlier = self.ledger.decided(unit, sha256) if sha256 else None",
                "        __import__('time').sleep(0.02)\n        earlier = self.ledger.decided(unit, sha256) if "
                "sha256 else None",
            )
        ],
        "every invoice takes 20 ms longer",
    ),
    "rerun-redecides": (
        ["money"],
        [
            ("invoice_agents/orchestrator.py", "        if earlier is not None:\n", "        if False:\n"),
            (
                "invoice_agents/validation.py",
                "        return [Flag(code=F.DUPLICATE_INVOICE,",
                "        return []\n        return [Flag(code=F.DUPLICATE_INVOICE,",
            ),
            ("invoice_agents/payment.py", 'if existing is not None and existing["status"] == "sent":', "if False:"),
            (
                "invoice_agents/payment.py",
                'return hashlib.sha256(f"{vendor_id}|{invoice_number.upper()}".encode()).hexdigest()[:32]',
                "return __import__('uuid').uuid4().hex",
            ),
        ],
        "a rerun decides every file again and the duplicate and payment-key checks are off",
    ),
    "bank-ignores-key": (
        ["chaos"],
        [
            (
                "invoice_agents/payment.py",
                '    if row:\n        receipt = {"status": "success", "transfer_id": row[0], "replayed": True}',
                "    if False:\n        receipt = {}",
            )
        ],
        "the mock bank ignores the idempotency key, so a retry after a lost answer pays again",
    ),
    "injection-paid": (
        ["traps"],
        [("invoice_agents/domain.py", "FlagCode.PROMPT_INJECTION: S.REVIEW", "FlagCode.PROMPT_INJECTION: S.INFO")],
        "text telling the system to approve becomes a note, so those invoices get paid",
    ),
}


def first_extraction() -> str:
    for p in sorted((ROOT / "fixtures/llm").glob("*.json")):
        if "You extract" in p.read_text()[:4000]:
            return p.name
    raise SystemExit("no recorded extraction in fixtures/llm")


def plant(name: str) -> bool:
    guards, edits, what = PLANTS[name]
    with tempfile.TemporaryDirectory(prefix=f"plant-{name}-") as tmp:
        copy = Path(tmp) / "repo"
        shutil.copytree(
            ROOT, copy, ignore=shutil.ignore_patterns(".venv", "var", ".git", "__pycache__", "e2e-artifacts")
        )
        for file, old, new in edits:
            if file == "<delete>":
                (copy / old.format(first_extraction=first_extraction())).unlink()
                continue
            text = (copy / file).read_text()
            if old not in text:
                raise SystemExit(f"plant {name}: text not found in {file}: {old!r}")
            (copy / file).write_text(text.replace(old, new, 1))
        args = [a for g in guards for a in ("--only", g)]
        p = subprocess.run([sys.executable, "-m", "eval.guards", *args], cwd=copy, capture_output=True, text=True)
    out = p.stdout.splitlines()
    print(f"== plant: {name} ({what}); guards: {', '.join(guards)}")
    for line in out:
        if line.endswith("FAIL") or "checks pass" in line:
            print("   " + line)
    caught = p.returncode == 1
    print(f"   exit {p.returncode}: {'CAUGHT' if caught else 'NOT CAUGHT'}\n")
    return caught


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", choices=sorted(PLANTS), action="append")
    a = ap.parse_args()
    missed = [n for n in a.only or PLANTS if not plant(n)]
    print("every plant caught" if not missed else f"NOT CAUGHT: {', '.join(missed)}")
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
