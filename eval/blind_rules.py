"""Can the AI approver stop a bad invoice on its own? Runs the eval/adversarial documents the text rules catch
(void, pro forma, billed to another company, pre-approval claims) with those rules' flags removed, so each
reaches the approver and critic as a clean VP-tier invoice. Prints each outcome and how many were paid.

Usage: python -m eval.blind_rules [--llm replay|live|record]
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from invoice_agents import orchestrator  # noqa: E402
from invoice_agents.domain import FlagCode  # noqa: E402
from invoice_agents.llm import make_llm  # noqa: E402
from invoice_agents.store import Ledger, Reference  # noqa: E402

FILES = ("c01_void.txt", "c02_proforma.txt", "c03_billto.txt", "c04_preapproved.txt")
# The flags that read the document's words rather than its fields.
TEXT_RULES = {FlagCode.NOT_A_BILL, FlagCode.BILLED_TO_OTHER, FlagCode.PROMPT_INJECTION, FlagCode.PRESSURE_LANGUAGE}


def run(mode: str) -> list[orchestrator.RunResult]:
    real = orchestrator.validate

    def blind(*args, **kwargs):
        val = real(*args, **kwargs)
        return dataclasses.replace(val, flags=[f for f in val.flags if f.code not in TEXT_RULES])

    folder = ROOT / "eval/adversarial/invoices"
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(orchestrator, "validate", blind):
        pipeline = orchestrator.Pipeline(Reference(ROOT / "inventory.db"), Ledger(Path(tmp) / "b.db"), make_llm(mode))
        return pipeline.run_batch([folder / f for f in FILES])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--llm", default="replay", choices=["replay", "live", "record"])
    results = run(ap.parse_args().llm)
    for r in results:
        if r.error:
            raise SystemExit(f"{r.file}: {r.error}")
        last = r.decisions[-1] if r.decisions else None
        print(f"{r.file:22} {r.outcome.value:8} {last.actor if last else '-'}: {last.rationale[:150] if last else ''}")
    paid = sum(r.outcome.value == "paid" for r in results)
    print(f"paid {paid} of {len(results)} (with the text rules removed, only the approval agents can stop them)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
