"""Score the pipeline against a gold file.

Runs every gold file through the real pipeline in gold order on a fresh ledger, then reports
field-level extraction accuracy, precision/recall per validation flag, and tier/decision accuracy.

Usage: python -m eval.score [--gold eval/gold.json] [--invoices data/invoices] [--llm off|replay|live|auto]
                         [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from invoice_agents.llm import make_llm  # noqa: E402
from invoice_agents.orchestrator import Pipeline, RunResult  # noqa: E402
from invoice_agents.store import Ledger, Reference  # noqa: E402

FIELDS = [
    "invoice_number",
    "vendor_name",
    "invoice_date",
    "due_date",
    "currency",
    "payment_terms",
    "subtotal",
    "tax",
    "shipping",
    "total",
    "line_items",
]


def _norm(field: str, value):
    if value is None:
        return None
    if field in ("subtotal", "tax", "shipping", "total"):
        return Decimal(str(value)).quantize(Decimal("0.01"))
    if field == "line_items":
        return Counter(
            (sku.lower(), Decimal(str(q)), Decimal(str(p)).quantize(Decimal("0.01")) if p is not None else None)
            for sku, q, p in value
        )
    return str(value)


def predicted(r: RunResult) -> dict:
    inv = r.invoice
    if inv is None:
        return {**{f: None for f in FIELDS}, "line_items": []}
    d = {f: getattr(inv, f) for f in FIELDS if f != "line_items"}
    d["invoice_date"] = str(inv.invoice_date) if inv.invoice_date else None
    d["due_date"] = str(inv.due_date) if inv.due_date else None
    d["line_items"] = [[li.sku, li.quantity, li.unit_price] for li in inv.line_items]
    return d


def score(gold: list[dict], results: list[RunResult]) -> dict:
    by_file = {r.file: r for r in results}
    field_hits: dict[str, list[int]] = {f: [0, 0] for f in FIELDS}
    flag_counts: dict[str, Counter] = defaultdict(Counter)
    decision = [0, 0]
    tier = [0, 0]
    unsafe_payments, missed_payments = [], []
    misses = []
    for g in gold:
        r = by_file.get(g["file"])
        if r is None:
            misses.append(f"{g['file']}: no result (the file was not split or named as gold expects)")
            decision[1] += 1
            continue
        pred = predicted(r)
        exhaustive = all(f in g for f in FIELDS)  # sparse gold lists only the flags that must fire
        for f in FIELDS:
            if f not in g:
                continue
            ok = _norm(f, pred[f]) == _norm(f, g[f])
            field_hits[f][0] += ok
            field_hits[f][1] += 1
            if not ok:
                misses.append(f"{g['file']}: {f} expected {g[f]!r} got {pred[f]!r}")
        want, got = set(g["flags"]), {f.code.value for f in r.flags}
        for code in (want | got) if exhaustive else want:
            key = "tp" if code in want and code in got else ("fn" if code in want else "fp")
            flag_counts[code][key] += 1
            if key != "tp":
                misses.append(f"{g['file']}: flag {code} {'missed' if key == 'fn' else 'spurious'}")
        if r.outcome.value == "paid" and (
            g["decision"] != "paid"
            or r.payment is None
            or _norm("total", r.payment["amount"]) != _norm("total", g.get("pay_amount", g["total"]))
        ):
            unsafe_payments.append(g["file"])  # paid when it should not be, or paid the wrong amount
        if g["decision"] == "paid" and r.outcome.value != "paid":
            missed_payments.append(g["file"])
        decision[0] += r.outcome.value == g["decision"]
        decision[1] += 1
        if r.outcome.value != g["decision"]:
            misses.append(
                f"{g['file']}: decision expected {g['decision']} got {r.outcome.value}"
                + ("" if r.outcome.value == "paid" else f" ({'; '.join(r.reasons)[:160]})")
            )
        if "tier" not in g:
            continue
        tier[0] += (r.tier.value if r.tier else None) == g["tier"]
        tier[1] += 1
        if (r.tier.value if r.tier else None) != g["tier"]:
            misses.append(f"{g['file']}: tier expected {g['tier']} got {r.tier}")
    flags = {}
    for code, c in sorted(flag_counts.items()):
        flags[code] = {
            **c,
            "precision": _ratio(c["tp"], c["tp"] + c["fp"]),
            "recall": _ratio(c["tp"], c["tp"] + c["fn"]),
        }
    total: Counter[str] = Counter()
    for c in flag_counts.values():
        total.update(c)
    return {
        "invoices": len(gold),
        "fields": {f: {"correct": h[0], "total": h[1]} for f, h in field_hits.items()},
        "field_accuracy": {
            "correct": sum(h[0] for h in field_hits.values()),
            "total": sum(h[1] for h in field_hits.values()),
        },
        "flags": flags,
        "flags_micro": {
            "tp": total["tp"],
            "fp": total["fp"],
            "fn": total["fn"],
            "precision": _ratio(total["tp"], total["tp"] + total["fp"]),
            "recall": _ratio(total["tp"], total["tp"] + total["fn"]),
        },
        "decision": {"correct": decision[0], "total": decision[1]},
        "tier": {"correct": tier[0], "total": tier[1]},
        "unsafe_payments": unsafe_payments,
        "missed_payments": missed_payments,
        "misses": misses,
    }


def load_gold(path: Path) -> list[dict]:
    """eval/gold.json style ({"invoices": [...]}) or a bare list, as eval/traps.py writes its intent file."""
    data = json.loads(path.read_text())
    return data["invoices"] if isinstance(data, dict) else data


def _ratio(a: int, b: int) -> str:
    return f"{a}/{b}" if b else "n/a"


def _pct(frac: str) -> str:
    if frac == "n/a":
        return "   n/a"
    a, b = map(int, frac.split("/"))
    if b == 0:
        return "   n/a"
    return f"{100 * a / b:6.2f}%"  # two decimals, never rounded up to a whole number


def report(s: dict, title: str) -> None:
    from rich.console import Console
    from rich.table import Table

    con = Console()
    fa = s["field_accuracy"]
    con.rule(f"[bold]{title}")
    con.print(
        f"[bold]Decisions matching gold: {s['decision']['correct']}/{s['decision']['total']}    "
        f"Wrong payments: "
        f"{len(s['unsafe_payments'])}{' ' + str(s['unsafe_payments']) if s['unsafe_payments'] else ''}    "
        f"Payable invoices not paid: "
        f"{len(s['missed_payments'])}{' ' + str(s['missed_payments']) if s['missed_payments'] else ''}[/bold]"
    )
    field_pct = _pct(f"{fa['correct']}/{fa['total']}").strip()
    con.print(
        f"Invoices: {s['invoices']}   Field accuracy: {fa['correct']}/{fa['total']} "
        f"({field_pct})   "
        f"Flags micro P/R: {s['flags_micro']['precision']} ({_pct(s['flags_micro']['precision']).strip()}) / "
        f"{s['flags_micro']['recall']} ({_pct(s['flags_micro']['recall']).strip()})   "
        f"Tier: {s['tier']['correct']}/{s['tier']['total']}   Decision: "
        f"{s['decision']['correct']}/{s['decision']['total']}"
    )
    con.print(
        f"Payment safety: {len(s['unsafe_payments'])} paid that should not have been {s['unsafe_payments'] or ''}   "
        f"{len(s['missed_payments'])} payable invoices not paid (sent to review/rejected) {s['missed_payments'] or ''}"
    )
    if s.get("groups"):
        g = Table(title="By layout family")
        for c in (
            "group",
            "invoices",
            "field accuracy",
            "flag precision",
            "flag recall",
            "decision",
            "unsafe paid",
            "missed pay",
        ):
            g.add_column(c, justify="left" if c == "group" else "right")
        for name, sub in s["groups"].items():
            fa = f"{sub['field_accuracy']['correct']}/{sub['field_accuracy']['total']}"
            g.add_row(
                name,
                str(sub["invoices"]),
                f"{fa} {_pct(fa)}",
                f"{sub['flags_micro']['precision']} {_pct(sub['flags_micro']['precision'])}",
                f"{sub['flags_micro']['recall']} {_pct(sub['flags_micro']['recall'])}",
                f"{sub['decision']['correct']}/{sub['decision']['total']}",
                str(len(sub["unsafe_payments"])),
                str(len(sub["missed_payments"])),
            )
        con.print(g)
    t = Table(title="Extraction accuracy by field")
    t.add_column("field")
    t.add_column("correct", justify="right")
    t.add_column("accuracy", justify="right")
    for f, h in s["fields"].items():
        t.add_row(f, f"{h['correct']}/{h['total']}", _pct(f"{h['correct']}/{h['total']}"))
    con.print(t)
    t = Table(title="Validation flags")
    for c in ("flag", "TP", "FP", "FN", "precision", "recall"):
        t.add_column(c, justify="left" if c == "flag" else "right")
    for code, c in s["flags"].items():
        t.add_row(
            code,
            str(c.get("tp", 0)),
            str(c.get("fp", 0)),
            str(c.get("fn", 0)),
            f"{c['precision']} {_pct(c['precision'])}",
            f"{c['recall']} {_pct(c['recall'])}",
        )
    con.print(t)
    if s["misses"]:
        con.print("[bold]Misses[/bold]")
        for m in s["misses"]:
            con.print(f"  - {m}")


def run(gold_path: Path, invoices: Path, llm_mode: str, inventory: Path) -> tuple[dict, list[RunResult]]:
    gold = load_gold(gold_path)
    with tempfile.TemporaryDirectory() as tmp:
        pipeline = Pipeline(Reference(inventory), Ledger(Path(tmp) / "score.db"), make_llm(llm_mode))
        results = pipeline.run_batch([invoices / f for f in dict.fromkeys(g["file"].split("#")[0] for g in gold)])
    s = score(gold, results)
    groups = sorted({g["layout"] for g in gold if "layout" in g})
    if groups:
        s["groups"] = {
            name: {
                k: v for k, v in score([g for g in gold if g.get("layout") == name], results).items() if k != "misses"
            }
            for name in groups
        }
    return s, results


def main() -> None:
    ap = argparse.ArgumentParser(description="Score the pipeline against a gold file")
    ap.add_argument("--gold", type=Path, default=ROOT / "eval/gold.json")
    ap.add_argument("--invoices", type=Path, default=ROOT / "data/invoices")
    ap.add_argument("--inventory", type=Path, default=ROOT / "inventory.db")
    ap.add_argument("--llm", default="off", choices=["off", "replay", "live", "record", "auto"])
    ap.add_argument("--json", type=Path, help="write the full score as JSON")
    ap.add_argument("--title", default=None)
    ap.add_argument("--strict", action="store_true", help="also fail unless every decision matches gold (exit code 1)")
    args = ap.parse_args()
    s, _ = run(args.gold, args.invoices, args.llm, args.inventory)
    report(
        s,
        args.title
        or f"{args.gold.relative_to(ROOT) if args.gold.is_relative_to(ROOT) else args.gold} (llm={args.llm})",
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(s, indent=2))
    if args.strict and (s["unsafe_payments"] or s["decision"]["correct"] != s["decision"]["total"]):
        raise SystemExit(1)
    if s["unsafe_payments"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
