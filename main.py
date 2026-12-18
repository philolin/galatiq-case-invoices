"""Acme invoice pipeline CLI.

  python main.py --invoice_path=data/invoices/invoice_1004.json   one invoice
  python main.py --invoice_path=data/invoices                     a whole folder, in filename order
  python main.py --replay <trace_id>                              audit trail and decision re-derivation
  python main.py --queue                                          open human-review items, and who resolved the rest
  python main.py --resolve <file or trace> --pay|--reject --by "Name" --note "why" [--second "Name"]
                                                                  a person answers a held invoice (--second: see README)
State (ledger, audit trail, payments) persists in var/ap_state.db, so re-running an invoice is detected
as a duplicate. Use --reset to start from an empty ledger.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rich.console import Console

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from invoice_agents import render  # noqa: E402
from invoice_agents.llm import make_llm  # noqa: E402
from invoice_agents.orchestrator import Pipeline, collect  # noqa: E402
from invoice_agents.resolve import Action, AlreadyResolved, ResolveRefused, resolve  # noqa: E402
from invoice_agents.store import Ledger, LedgerBusy, Reference  # noqa: E402


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Multi-agent invoice processing: ingest, validate, approve, pay.")
    ap.add_argument("--invoice_path", type=Path, help="invoice file or folder of invoices")
    ap.add_argument(
        "--llm",
        default="off",
        choices=["off", "auto", "live", "record", "replay"],
        help="off (default) = rules only, fully offline. auto = live LLM if XAI_API_KEY or GEMINI_API_KEY is set, "
        "else recorded responses if present. Every dev invoice is decided correctly without an LLM.",
    )
    ap.add_argument("--state", type=Path, default=ROOT / "var" / "ap_state.db", help="ledger database")
    ap.add_argument("--inventory", type=Path, default=ROOT / "inventory.db")
    ap.add_argument("--reset", action="store_true", help="delete the ledger first (payments, audit, queue)")
    ap.add_argument("--replay", metavar="TRACE_ID", help="show the audit trail for a run and re-derive its decision")
    ap.add_argument("--queue", action="store_true", help="list the open human-review queue")
    ap.add_argument("--resolve", metavar="FILE_OR_TRACE", help="answer a held invoice: pay it or reject it (a person)")
    answer = ap.add_mutually_exclusive_group()
    answer.add_argument("--pay", action="store_true", help="with --resolve: pay it, once, through the bank")
    answer.add_argument("--reject", action="store_true", help="with --resolve: do not pay it")
    ap.add_argument("--by", help="with --resolve: your name, written in the audit trail")
    ap.add_argument("--second", help="with --resolve --pay: a second person; needed over $25,000 or for security holds")
    ap.add_argument("--note", help="with --resolve: why, written in the audit trail")
    ap.add_argument("--json", action="store_true", help="print results as JSON instead of cards")
    ap.add_argument("--summary-only", action="store_true", help="skip per-invoice cards")
    return ap


def _replay(console: Console, ledger: Ledger, trace_id: str) -> int:
    row = ledger.run(trace_id)
    if row is None:
        console.print(f"[red]No run with trace id {trace_id}[/red]")
        return 1
    return 0 if render.replay(console, row, ledger.audit_trail(row["trace_id"])) else 1


def _resolve(console: Console, ledger: Ledger, args: argparse.Namespace) -> int:
    try:
        action = Action.PAY if args.pay else Action.REJECT
        done = resolve(ledger, args.resolve, action, args.by, args.note, args.second)
    except AlreadyResolved as e:
        console.print(f"[yellow]{e}[/yellow]")
        return 0 if e.decision == ("paid" if args.pay else "rejected") else 1
    except ResolveRefused as e:
        console.print(f"[red]{e}[/red]")
        return 1
    except LedgerBusy as e:
        console.print(f"[red]{e}[/red]")
        return 1
    console.print(f"[green]{done.summary()}[/green]")
    return 0


def _queue(console: Console, ledger: Ledger) -> int:
    queue = ledger.review_queue()
    if not queue:
        console.print("Nothing is waiting for a person.")
    for item in queue:
        console.print(
            f"[yellow]●[/yellow] {item['file']} · {item['invoice_number']} · "
            f"{item['vendor_name'] or 'no vendor'} · "
            f"{render.money(item['total'], item['currency'])} · confidence {item['confidence']} · fields "
            f"{item['flagged_fields_json']}"
        )
        for reason in json.loads(item["reasons_json"]):
            console.print(f"    - {reason}")
    answered = ledger.resolutions()
    if answered:
        console.print("\n[bold]Answered by a person[/bold]")
    for r in answered:
        what = {"paid": "paid", "rejected": "rejected", "superseded": "closed, replaced by its other version"}
        console.print(
            f"[green]✓[/green] {r['file']} · {r['invoice_number'] or 'no number'} · {what[r['decision']]} by "
            f"{r['by_name']}{' and ' + r['second_by'] if r['second_by'] else ''} · "
            f"{r['at'][:16].replace('T', ' ')} UTC · {r['note']}"
        )
    return 0


def _process(console: Console, ledger: Ledger, args: argparse.Namespace) -> int:
    llm = make_llm(args.llm)
    reference = Reference(args.inventory)
    if reference.unavailable:
        console.print(
            f"[red]The inventory could not be read: {reference.unavailable}.[/red] Every invoice will be held until it "
            f"can. Fix it with [bold]python seed_inventory.py[/bold] (or delete {args.inventory.name} and run again), "
            "then run this again: held-for-this-reason invoices are decided afresh."
        )
    pipeline = Pipeline(reference, ledger, llm, advise=llm is not None)  # held invoices get an AI suggestion
    paths = collect(args.invoice_path)
    if not args.json:
        mode = llm.label if llm else "off (rules only: deterministic extraction and approval)"
        console.print(
            f"[bold]Acme AP pipeline[/bold] · {len(paths)} invoice(s) · LLM: {mode} · ledger: "
            f"{args.state.relative_to(ROOT) if args.state.is_relative_to(ROOT) else args.state}"
        )
    results = []
    try:
        for result in pipeline.decide(paths):
            results.append(result)
            if args.json:
                print(result.model_dump_json())
            elif not args.summary_only:
                console.print(render.card(result))
    except LedgerBusy as e:
        console.print(f"[red]{e}[/red]")
        return 1
    batch = (
        args.state.parent / "last_batch.json"
    )  # what this run covered, so the results page shows this run and not the whole ledger
    batch.write_text(json.dumps([r.trace_id for r in results]))
    if not args.json:
        if len(results) > 1:
            console.print(render.summary(results, console.width))
        console.print(render.totals_line(results))
        console.print(
            "[dim]Audit trail: python main.py --replay <trace>   Review queue: python main.py --queue   Dashboard: "
            "python dashboard.py[/dim]"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = _parser()
    args = ap.parse_args(argv)
    console = Console()

    if args.reset:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{args.state}{suffix}").unlink(missing_ok=True)
    ledger = Ledger(args.state)

    if args.replay:
        return _replay(console, ledger, args.replay)
    if args.resolve:
        if not (args.pay or args.reject):
            ap.error("--resolve needs --pay or --reject")
        return _resolve(console, ledger, args)
    if args.queue:
        return _queue(console, ledger)
    if not args.invoice_path:
        ap.error("--invoice_path is required (or use --replay / --queue / --resolve)")
    if not args.invoice_path.exists():
        ap.error(f"{args.invoice_path} does not exist")
    return _process(console, ledger, args)


if __name__ == "__main__":
    sys.exit(main())
