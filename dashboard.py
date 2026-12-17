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
    "held": ("Held for review", "warn", "Nothing was paid. Each card says which team acts next. When that is done, accounts payable pays or "
                                        "turns down the invoice by hand; this system does not do that last step."),
    "rejected": ("Rejected", "bad", "Not paid, and should not be paid as sent."),
    "paid": ("Paid", "ok", "Every check passed and the money was sent once."),
}

CSS = """
:root{--bg:#f6f5f1;--card:#fff;--ink:#1c1b18;--muted:#625f58;--line:#e3e1da;--ok:#1d6b45;--okbg:#e3f2e9;--bad:#a8231a;--badbg:#fbe9e7;
--warn:#8a4b00;--warnbg:#fdf0dc;--who:#2b3a67;--whobg:#eef0f6}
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
.inv.copy{padding:10px 16px;background:#faf9f6}
.top{display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}.top h3{margin:0;font-size:16px;flex:1}.top .amt{font-weight:700;font-size:16px;font-variant-numeric:tabular-nums}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-weight:700;font-size:12px;letter-spacing:.02em;white-space:nowrap}
.badge.ok{background:var(--okbg);color:var(--ok)}.badge.bad{background:var(--badbg);color:var(--bad)}.badge.warn{background:var(--warnbg);color:var(--warn)}
dl.facts{display:grid;grid-template-columns:110px 1fr;gap:6px 12px;margin:10px 0 0}dl.facts dt{font-weight:700;color:var(--muted)}dl.facts dd{margin:0}
dl.facts ul,dl.facts ol{margin:0;padding-left:20px}dl.facts li{margin-bottom:2px}
.who{display:inline-block;background:var(--whobg);color:var(--who);border-radius:4px;padding:0 7px;font-size:12px;font-weight:700;margin-right:6px;white-space:nowrap}
.file{color:var(--muted);font-size:13px;margin-top:8px}
details{margin-top:6px}summary{cursor:pointer;color:var(--muted);font-size:13px}
.detail{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:10px}.detail .full{grid-column:1/-1}.detail h4{margin:0 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:left;padding:4px 6px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:500}
.num{text-align:right;font-variant-numeric:tabular-nums}.mono{font:12px ui-monospace,SFMono-Regular,Menlo,monospace}
footer{color:var(--muted);font-size:13px;margin-top:40px}
@media (max-width:720px){.tiles{grid-template-columns:1fr}.detail{grid-template-columns:1fr}dl.facts{grid-template-columns:1fr}main,header{padding-left:16px;padding-right:16px}}
"""


def e(s) -> str:
    return html.escape(str(s)) if s not in (None, "") else "—"


def money(amount, currency) -> str:
    return "—" if amount in (None, "") else _money(amount, currency)


def _copy_of(res: dict) -> str | None:
    return next((f["evidence"].get("prior_file") for f in res.get("flags", []) if f["code"] == FlagCode.DUPLICATE_INVOICE), None)


def render(ledger: Ledger, run_log: str | None = None, batch: list[str] | None = None) -> str:
    """The whole ledger, or only the decisions one run covered (batch: its trace ids)."""
    rows = ledger.runs()
    # a retryable hold that a later run of the same file decided again is history, not a decision
    retried = {r["trace_id"] for i, r in enumerate(rows) if r["retryable"] and any(x["file"] == r["file"] and x["outcome"] for x in rows[i + 1:])}
    runs = [(r, json.loads(r["result_json"]) if r["result_json"] else {}) for r in rows
            if r["outcome"] and r["trace_id"] not in retried and (batch is None or r["trace_id"] in batch)]
    files = {r["file"] for r, _ in runs}
    by_decision: dict[str, list] = defaultdict(list)
    for r, res in runs:
        by_decision[r["outcome"]].append((r, res))
    later: dict[str, list] = defaultdict(list)  # earlier file -> later files that revise or may repeat it
    for r, res in runs:
        for f in res.get("flags", []):
            kind = {FlagCode.REVISED_INVOICE: "a revision", FlagCode.POSSIBLE_DUPLICATE: "a possible repeat", FlagCode.DUPLICATE_INVOICE: "a duplicate copy"}.get(f["code"])
            if kind and f["evidence"].get("prior_file") in files:
                later[f["evidence"]["prior_file"]].append((r["file"], kind, r["outcome"]))
    count = {k: sum(r["outcome"] == k for r, _ in runs) for k in DECISIONS}
    paid_by_ccy: dict[str, Decimal] = defaultdict(Decimal)
    for r, res in runs:
        if r["outcome"] == "paid":
            paid_by_ccy[res["payment"]["currency"]] += Decimal(res["payment"]["amount"])
    paid_total = ", ".join(money(v, k) for k, v in paid_by_ccy.items()) or "$0.00"
    n_copies = sum(_copy_of(res) is not None for _, res in runs)
    sub = {"held": "a team must act before anything is paid", "rejected": "not paid" + (f"; {n_copies} are duplicate copies" if n_copies else ""),
           "paid": f"{paid_total} sent"}
    when = datetime.fromisoformat(runs[-1][0]["finished_at"]).astimezone().strftime("%B %-d, %Y at %-I:%M %p") if runs else None
    intro = (f"{len(runs)} invoice files checked on {when}."
             + (f" {n_copies} of them are duplicate copies of another file and were not paid again." if n_copies else "")
             if runs else "Nothing has been checked yet.")

    out = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
           f"<title>Invoice results</title><style>{CSS}</style></head><body>",
           f"<header><h1>Invoice results</h1><p>{e(intro)} Each card says what was decided, why, and what happens next.</p></header><main>",
           "<div class='tiles'>"]
    for key, (label, cls, _) in DECISIONS.items():
        out.append(f"<a class='tile {cls}' href='#{key}' data-testid='tile-{key}'><div class='n'>{count[key]}</div>"
                   f"<div class='l'>{e(label)}</div><div class='s'>{e(sub[key])}</div></a>")
    out.append("</div>")
    if not runs:
        out.append("<p data-testid='empty'>No invoice files were found, so nothing was checked and nothing was paid. "
                   "Put invoice files (PDF, text, JSON, CSV or XML) in the folder and run it again.</p>")
    for key, (label, cls, meaning) in DECISIONS.items():
        items = by_decision[key]
        if not runs:
            break
        out.append(f"<h2 id='{key}'>{e(label)} <small>({len(items)})</small></h2><p class='lead'>{e(meaning)}</p>")
        if not items:
            out.append("<p>None.</p>")
        for r, res in items:
            out.append(_copy_card(ledger, r, res) if _copy_of(res) else _card(ledger, r, res, later.get(r["file"], [])))
    source = f"<a href='{e(run_log)}'>the output of the run that made it</a>" if run_log else "the output of <span class='mono'>./run.sh</span>"
    out.append(f"<footer><b>For the people who run this system.</b> The page shows the decisions recorded in <span class='mono'>var/ap_state.db</span>; see {source}. "
               "To recheck one decision from its audit trail, run <span class='mono'>python main.py --replay &lt;trace&gt;</span> "
               "with the trace shown in that invoice's details.</footer></main></body></html>")
    return "".join(out)


def _steps(res: dict) -> str:
    return "".join(f"<li><span class='who'>{e(s['who'])}</span>{e(s['what'])}</li>" for s in res.get("next_steps", []))


def _money_line(res: dict) -> str:
    p = res.get("payment")
    return f"Paid {money(p['amount'], p['currency'])} to {e(p['payee'])} (transfer {e(p['transfer_id'])})" if p else "Not paid"


def _details(ledger: Ledger, r, res: dict) -> str:
    inv = res.get("invoice") or {}
    return (f"<details><summary>Show what was read and checked</summary><div class='detail'>{_read(inv, res)}{_checks(res)}{_approval(res)}"
            f"{_audit(ledger, r['trace_id'])}</div></details>")


def _card(ledger: Ledger, r, res: dict, later: list = ()) -> str:
    label, cls, _ = DECISIONS[r["outcome"]]
    inv = res.get("invoice") or {}
    vendor = e(inv.get("vendor_name")) if inv.get("vendor_name") else "<i>(no sender printed)</i>"  # as printed: a look-alike name must not borrow the approved one
    number = inv.get("invoice_number") or "no invoice number"
    reasons = "".join(f"<li>{e(x)}</li>" for x in res.get("reasons", []))
    also = res.get("also_found", [])
    notes = [f["message"].rstrip(".") + "." for f in res.get("flags", []) if SEVERITY[FlagCode(f["code"])] is Severity.INFO]
    return (f"<article class='inv {cls}' data-file='{e(r['file'])}' data-decision='{e(r['outcome'])}'>"
            f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>{vendor} · {e(number)}</h3>"
            f"<span class='amt'>{money(r['total'], r['currency'])}</span></div>"
            f"<dl class='facts'><dt>Money</dt><dd data-testid='money'>{_money_line(res)}</dd>"
            f"<dt>Why</dt><dd><ul data-testid='reason'>{reasons}</ul></dd>"
            + (f"<dt>Also found</dt><dd><ul>{''.join(f'<li>{e(x)}</li>' for x in also)}</ul></dd>" if also else "")
            + f"<dt>Next step</dt><dd><ol data-testid='next'>{_steps(res)}</ol></dd>"
            + (f"<dt>Good to know</dt><dd>{e(' '.join(notes))}</dd>" if notes else "")
            + "".join(f"<dt>See also</dt><dd>{e(f)} is {kind} of this invoice and is {DECISIONS[o][0].lower()}.</dd>" for f, kind, o in later)
            + f"</dl><div class='file'>File {e(r['file'])}</div>{_details(ledger, r, res)}</article>")


def _copy_card(ledger: Ledger, r, res: dict) -> str:
    label, cls, _ = DECISIONS[r["outcome"]]
    return (f"<section class='inv copy {cls}' data-file='{e(r['file'])}' data-decision='{e(r['outcome'])}'>"
            f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>Duplicate copy of {e(_copy_of(res))}</h3></div>"
            f"<dl class='facts'><dt>Money</dt><dd data-testid='money'>{_money_line(res)}</dd>"
            f"<dt>Why</dt><dd><ul data-testid='reason'>{''.join(f'<li>{e(x)}</li>' for x in res.get('reasons', []))}</ul></dd>"
            f"<dt>Next step</dt><dd><ol data-testid='next'>{_steps(res)}</ol></dd></dl><div class='file'>File {e(r['file'])}</div>{_details(ledger, r, res)}</section>")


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
            f"<p>Recheck this decision: <span class='mono'>python main.py --replay {e(trace_id)}</span></p>"
            f"<table><tr><th>Time (UTC)</th><th>Step</th><th>By</th><th>Result</th></tr>{rows}</table></div>")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state", type=Path, default=ROOT / "var" / "ap_state.db")
    ap.add_argument("--batch", type=Path, help="show only the decisions listed in this file (main.py writes var/last_batch.json)")
    ap.add_argument("--export", type=Path, default=ROOT / "var" / "dashboard.html", help="where to write the page")
    args = ap.parse_args()
    if not args.state.exists():
        raise SystemExit(f"{args.state} not found. Run: python main.py --invoice_path=data/invoices")
    args.export.parent.mkdir(parents=True, exist_ok=True)
    log = args.export.parent / "run.log"
    batch = json.loads(args.batch.read_text()) if args.batch else None
    args.export.write_text(render(Ledger(args.state), log.name if log.exists() else None, batch))
    print(f"Wrote {args.export}")


if __name__ == "__main__":
    main()
