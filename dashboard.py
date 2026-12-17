"""Write the results dashboard: one static HTML page that shows every invoice's decision, the reason,
and what a person does next. It reads the ledger only, needs no server, and loads nothing from the internet.

  python dashboard.py                      write var/dashboard.html
  python dashboard.py --export out.html    write it somewhere else
"""
from __future__ import annotations

import argparse
import html
import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from invoice_agents.domain import SEVERITY, FlagCode, Severity, money as _money
from invoice_agents.store import Ledger

ROOT = Path(__file__).resolve().parent
SEVERITY_WORDS = {Severity.BLOCK: "Stops payment", Severity.REVIEW: "Needs a person", Severity.INFO: "Note"}

# Display order is the order of urgency: what needs a person first.
DECISIONS = {
    "held": ("Held for review", "warn", "Needs action", "Nothing was paid. A person must take the step listed before it can be paid or turned down."),
    "rejected": ("Rejected", "bad", "Rejected", "Not paid and should not be paid as sent. Tell the vendor the reason."),
    "paid": ("Paid", "ok", "Paid", "Every check passed and the money was sent."),
}

CSS = """
:root{--bg:#f6f5f1;--card:#fff;--ink:#1c1b18;--muted:#686660;--line:#e3e1da;--ok:#1d6b45;--okbg:#e3f2e9;--bad:#a8231a;--badbg:#fbe9e7;
--warn:#8a4b00;--warnbg:#fdf0dc}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink)}
header{background:var(--card);border-bottom:1px solid var(--line);padding:22px max(32px,calc((100% - 1060px)/2 + 32px))}h1{font-size:22px;margin:0}header p{margin:4px 0 0;color:var(--muted)}
main{max-width:1060px;margin:0 auto;padding:24px 32px 60px}
.tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
.tile{display:block;text-decoration:none;color:inherit;background:var(--card);border:1px solid var(--line);border-top:5px solid;border-radius:10px;padding:14px 18px}
.tile.warn{border-top-color:var(--warn)}.tile.bad{border-top-color:var(--bad)}.tile.ok{border-top-color:var(--ok)}
.tile .n{font-size:30px;font-weight:700;line-height:1.1}.tile .l{font-weight:600}.tile .s{color:var(--muted);font-size:13px}
.tile.warn .n{color:var(--warn)}.tile.bad .n{color:var(--bad)}.tile.ok .n{color:var(--ok)}
h2{font-size:18px;margin:34px 0 4px}h2 small{font-weight:400;color:var(--muted);font-size:14px}.lead{margin:0 0 12px;color:var(--muted)}
.inv{background:var(--card);border:1px solid var(--line);border-left:5px solid;border-radius:10px;padding:14px 18px;margin-bottom:12px}
.inv.warn{border-left-color:var(--warn)}.inv.bad{border-left-color:var(--bad)}.inv.ok{border-left-color:var(--ok)}
.top{display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}.top h3{margin:0;font-size:16px;flex:1}.top .amt{font-weight:700;font-size:16px;font-variant-numeric:tabular-nums}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-weight:700;font-size:12px;letter-spacing:.02em;white-space:nowrap}
.badge.ok{background:var(--okbg);color:var(--ok)}.badge.bad{background:var(--badbg);color:var(--bad)}.badge.warn{background:var(--warnbg);color:var(--warn)}
.meta{color:var(--muted);font-size:13px;margin-top:2px}.why{margin:10px 0 0}.label{font-weight:700}
.next{margin:10px 0 0;background:#faf9f6;border:1px solid var(--line);border-radius:8px;padding:8px 12px}.next ol{margin:4px 0 0;padding-left:22px}
.note{margin:8px 0 0;font-size:13px;color:var(--muted)}
details{margin-top:10px}summary{cursor:pointer;color:var(--muted);font-size:13px}
.detail{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:10px}.detail .full{grid-column:1/-1}.detail h4{margin:0 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:left;padding:4px 6px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:500}
.num{text-align:right;font-variant-numeric:tabular-nums}.mono{font:12px ui-monospace,SFMono-Regular,Menlo,monospace}
footer{color:var(--muted);font-size:13px;margin-top:40px}
@media (max-width:720px){.tiles{grid-template-columns:1fr}.detail{grid-template-columns:1fr}main,header{padding-left:16px;padding-right:16px}}
"""


def e(s) -> str:
    return html.escape(str(s)) if s not in (None, "") else "—"


def money(amount, currency) -> str:
    return "—" if amount in (None, "") else _money(amount, currency)


def render(ledger: Ledger) -> str:
    runs = [r for r in ledger.runs() if r["outcome"]]
    by_decision: dict[str, list] = defaultdict(list)
    for r in runs:
        by_decision[r["outcome"]].append((r, json.loads(r["result_json"]) if r["result_json"] else {}))
    paid_by_ccy: dict[str, Decimal] = defaultdict(Decimal)
    for r, res in by_decision["paid"]:
        paid_by_ccy[res["payment"]["currency"]] += Decimal(res["payment"]["amount"])
    paid_total = ", ".join(money(v, k) for k, v in paid_by_ccy.items()) or "$0.00"
    sub = {"held": "need someone to act", "rejected": "not paid", "paid": f"{paid_total} sent"}
    when = datetime.fromisoformat(runs[-1]["finished_at"]).astimezone().strftime("%B %-d, %Y at %-I:%M %p") if runs else "—"

    out = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>Invoice results</title><style>{CSS}</style></head><body>",
           f"<header><h1>Invoice results</h1><p>{len(runs)} invoices checked on {e(when)}. Every decision below explains itself; "
           "open “Show details” on any invoice to see exactly what was read from it.</p></header><main>",
           "<div class='tiles'>"]
    for key, (label, cls, heading, _) in DECISIONS.items():
        out.append(f"<a class='tile {cls}' href='#{key}' data-testid='tile-{key}'><div class='n'>{len(by_decision[key])}</div>"
                   f"<div class='l'>{e(label)}</div><div class='s'>{e(sub[key])}</div></a>")
    out.append("</div>")
    if not runs:
        out.append("<p data-testid='empty'>No invoice files were found, so nothing was checked and nothing was paid. "
                   "Put invoice files (PDF, text, JSON, CSV or XML) in the folder and run it again.</p>")
    for key, (label, cls, heading, meaning) in DECISIONS.items():
        items = by_decision[key]
        out.append(f"<h2 id='{key}'>{e(heading)} <small>({len(items)})</small></h2><p class='lead'>{e(meaning)}</p>")
        if not items:
            out.append("<p>None.</p>")
        for r, res in items:
            out.append(_card(ledger, r, res, label, cls))
    out.append("<footer>Generated offline from the run's ledger. Each invoice's full audit trail can be replayed with "
               "<span class='mono'>python main.py --replay &lt;trace&gt;</span>.</footer></main></body></html>")
    return "".join(out)


def _card(ledger: Ledger, r, res: dict, label: str, cls: str) -> str:
    inv = res.get("invoice") or {}
    vendor = inv.get("vendor_name") or "Unknown sender"  # as printed: a look-alike name must not borrow the approved one
    number = inv.get("invoice_number") or "no invoice number"
    steps = "".join(f"<li>{e(s['who'])}: {e(s['what'])}</li>" for s in res.get("next_steps", []))
    notes = [f["message"] for f in res.get("flags", []) if SEVERITY[FlagCode(f["code"])] is Severity.INFO]
    note = f"<p class='note'><span class='label'>Good to know:</span> {e(' '.join(n.rstrip('.') + '.' for n in notes))}</p>" if notes else ""
    return (f"<article class='inv {cls}' data-file='{e(r['file'])}' data-decision='{e(r['outcome'])}'>"
            f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>{e(vendor)} · {e(number)}</h3>"
            f"<span class='amt'>{money(r['total'], r['currency'])}</span></div>"
            f"<div class='meta'>File {e(r['file'])}</div>"
            f"<p class='why'><span class='label'>Why:</span> <span data-testid='reason'>{e(res.get('reason'))}</span></p>"
            f"<div class='next'><span class='label'>What to do next</span><ol data-testid='next'>{steps}</ol></div>{note}"
            f"<details><summary>Show details</summary><div class='detail'>{_read(inv, res)}{_checks(res)}{_approval(res)}{_audit(ledger, r['trace_id'])}</div></details>"
            "</article>")


def _read(inv: dict, res: dict) -> str:
    if not inv:
        return f"<div class='full'><h4>What was read</h4><p>{e(res.get('error') or 'The file could not be read.')}</p></div>"
    cur = inv.get("currency")
    lines = "".join(f"<tr><td>{e(l['description'])}</td><td class='num'>{e(l['quantity'])}</td><td class='num'>{money(l['unit_price'], cur)}</td>"
                    f"<td>{e(l.get('note'))}</td></tr>" for l in inv["line_items"])
    due = inv.get("due_date") or inv.get("unparsed", {}).get("due_date")
    facts = [("Vendor as printed", inv.get("vendor_name")), ("Invoice number", inv.get("invoice_number")), ("Invoice date", inv.get("invoice_date")),
             ("Due date", due), ("Payment terms", inv.get("payment_terms")), ("Subtotal", money(inv.get("subtotal"), cur)),
             ("Tax", money(inv.get("tax"), cur)), ("Shipping", money(inv.get("shipping"), cur)), ("Total", money(inv.get("total"), cur))]
    return ("<div class='full'><h4>What was read from the invoice</h4><table>"
            + "".join(f"<tr><th>{k}</th><td>{e(v)}</td></tr>" for k, v in facts)
            + f"</table><table><tr><th>Item</th><th class='num'>Qty</th><th class='num'>Unit price</th><th>Note</th></tr>{lines}</table></div>")


def _checks(res: dict) -> str:
    flags = res.get("flags", [])
    rows = "".join(f"<tr data-rule='{e(f['code'])}'><td>{SEVERITY_WORDS[SEVERITY[FlagCode(f['code'])]]}</td><td>{e(f['message'])}</td></tr>" for f in flags)
    return f"<div><h4>Checks that raised something</h4><table>{rows or '<tr><td>None. Every check passed.</td></tr>'}</table></div>"


def _approval(res: dict) -> str:
    rows = "".join(f"<tr><td class='mono'>{e(d['actor'])}</td><td>{e(d['verdict'])}</td><td>{e(d['rationale'])}</td></tr>" for d in res.get("decisions", []))
    p = res.get("payment")
    pay = (f"<p>Paid {money(p['amount'], p['currency'])} to {e(p['payee'])}, transfer <span class='mono'>{e(p['transfer_id'])}</span>.</p>"
           if p else "<p>No payment was made.</p>")
    return f"<div><h4>Approval</h4><table>{rows}</table>{pay}</div>"


def _audit(ledger: Ledger, trace_id: str) -> str:
    rows = "".join(f"<tr><td class='mono'>{e(ev['ts'][11:19])}</td><td>{e(ev['stage'])}</td><td class='mono'>{e(ev['actor'])}</td><td>{e(ev['verdict'])}</td></tr>"
                   for ev in ledger.audit_trail(trace_id))
    return (f"<div class='full'><h4>Audit trail · trace <span class='mono'>{e(trace_id)}</span></h4>"
            f"<table><tr><th>Time (UTC)</th><th>Step</th><th>By</th><th>Result</th></tr>{rows}</table></div>")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state", type=Path, default=ROOT / "var" / "ap_state.db")
    ap.add_argument("--export", type=Path, default=ROOT / "var" / "dashboard.html", help="where to write the page")
    args = ap.parse_args()
    if not args.state.exists():
        raise SystemExit(f"{args.state} not found. Run: python main.py --invoice_path=data/invoices")
    args.export.parent.mkdir(parents=True, exist_ok=True)
    args.export.write_text(render(Ledger(args.state)))
    print(f"Wrote {args.export}")


if __name__ == "__main__":
    main()
