"""Local dashboard: every invoice's outcome and reason, the human review queue, and each audit trail.

  python dashboard.py                      serve http://127.0.0.1:8765 (reads var/ap_state.db live)
  python dashboard.py --export out.html    write a static snapshot
Standard library only, no network access, no JavaScript dependencies.
"""
from __future__ import annotations

import argparse
import html
import json
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from invoice_agents.store import Ledger

ROOT = Path(__file__).resolve().parent
OUTCOME = {"paid": ("Paid", "ok"), "rejected": ("Rejected", "bad"), "human_review": ("Needs review", "warn")}
SEV = {"block": "bad", "review": "warn", "escalate": "info", "info": "muted"}

CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e4e3de;--ok:#1f7a4d;--okbg:#e5f3ec;--bad:#b42318;--badbg:#fdecea;
--warn:#a15c07;--warnbg:#fef3e2;--info:#1d5fa8;--infobg:#e8f0fb}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--ink)}
header{padding:20px 28px;border-bottom:1px solid var(--line);background:var(--card)}h1{font-size:20px;margin:0}header p{margin:4px 0 0;color:var(--muted)}
main{padding:20px 28px;max-width:1280px}h2{font-size:15px;margin:28px 0 10px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.tiles{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.tile .n{font-size:26px;font-weight:650}.tile .l{color:var(--muted)}.tile.ok .n{color:var(--ok)}.tile.bad .n{color:var(--bad)}.tile.warn .n{color:var(--warn)}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-weight:600;font-size:12px;white-space:nowrap}
.badge.ok{background:var(--okbg);color:var(--ok)}.badge.bad{background:var(--badbg);color:var(--bad)}.badge.warn{background:var(--warnbg);color:var(--warn)}
.badge.info{background:var(--infobg);color:var(--info)}.badge.muted{background:#eee;color:var(--muted)}
.queue{display:grid;grid-template-columns:repeat(auto-fill,minmax(380px,1fr));gap:12px}
.q{background:var(--card);border:1px solid var(--line);border-left:4px solid var(--warn);border-radius:10px;padding:12px 14px}
.q h3{margin:0 0 4px;font-size:14px}.q .meta{color:var(--muted);font-size:12px}.q ul{margin:8px 0 0;padding-left:18px}
.chip{display:inline-block;background:#f0efea;border-radius:6px;padding:1px 6px;margin:2px 4px 0 0;font:12px ui-monospace,monospace}
.conf{height:6px;background:#eee;border-radius:3px;margin-top:6px;overflow:hidden}.conf i{display:block;height:100%;background:var(--warn)}
details.inv{background:var(--card);border:1px solid var(--line);border-radius:10px;margin-bottom:8px}
details.inv summary{list-style:none;cursor:pointer;display:grid;grid-template-columns:120px 210px 90px 1fr 110px 60px;gap:12px;padding:10px 14px;align-items:baseline}
details.inv summary::-webkit-details-marker{display:none}details.inv[open] summary{border-bottom:1px solid var(--line)}
.file{font:12px ui-monospace,monospace;color:var(--muted)}.amt{text-align:right;font-variant-numeric:tabular-nums}.why{color:var(--ink)}
.body{padding:12px 16px;display:grid;grid-template-columns:1fr 1fr;gap:18px}.body h4{margin:0 0 6px;font-size:12px;text-transform:uppercase;color:var(--muted)}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:left;padding:4px 6px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:500}.mono{font:12px ui-monospace,monospace}.full{grid-column:1/-1}.changed{color:#7a2ea0;font-weight:600}
.cols{display:grid;grid-template-columns:120px 210px 90px 1fr 110px 60px;gap:12px;padding:0 14px 6px;color:var(--muted);font-size:12px}
"""


def money(amount, currency) -> str:
    if amount in (None, ""):
        return "—"
    a = Decimal(str(amount))
    return f"{'-' if a < 0 else ''}${abs(a):,.2f}" if currency in (None, "USD") else f"{a:,.2f} {currency}"


def e(s) -> str:
    return html.escape(str(s)) if s is not None else "—"


def render(ledger: Ledger, live: bool) -> str:
    runs = [r for r in ledger.runs() if r["outcome"]]
    results = {r["trace_id"]: json.loads(r["result_json"]) for r in runs if r["result_json"]}
    queue = ledger.review_queue()
    paid = [r for r in runs if r["outcome"] == "paid"]
    paid_by_ccy: dict[str, Decimal] = {}
    for r in paid:
        paid_by_ccy[r["currency"] or "USD"] = paid_by_ccy.get(r["currency"] or "USD", Decimal(0)) + Decimal(r["total"])
    llm_modes = sorted({res.get("llm", "off") for res in results.values()})
    tiles = [("ok", len(paid), "paid · " + (", ".join(money(v, k) for k, v in paid_by_ccy.items()) or "$0.00")),
             ("bad", sum(r["outcome"] == "rejected" for r in runs), "rejected with a reason"),
             ("warn", len(queue), "waiting in the review queue"), ("", len(runs), "invoices processed")]
    out = [f"<!doctype html><html><head><meta charset='utf-8'><title>Acme AP pipeline</title>",
           "<meta http-equiv='refresh' content='5'>" if live else "", f"<style>{CSS}</style></head><body>",
           f"<header><h1>Acme AP · invoice pipeline</h1><p>Ledger {e(ledger.path.name)} · LLM mode: {e(', '.join(llm_modes) or 'n/a')} · "
           "every row expands to its checks, approval trail and audit log</p></header><main>",
           "<div class='tiles'>" + "".join(f"<div class='tile {c}'><div class='n'>{n}</div><div class='l'>{e(l)}</div></div>" for c, n, l in tiles) + "</div>"]

    out.append(f"<h2>Review queue ({len(queue)})</h2>")
    if not queue:
        out.append("<p>Nothing waiting for a human.</p>")
    out.append("<div class='queue'>")
    for q in queue:
        conf = q["confidence"] if q["confidence"] is not None else 0
        fields = "".join(f"<span class='chip'>{e(f)}</span>" for f in json.loads(q["flagged_fields_json"] or "[]"))
        reasons = "".join(f"<li>{e(x)}</li>" for x in json.loads(q["reasons_json"] or "[]"))
        out.append(f"<div class='q'><h3>{e(q['invoice_number'] or 'no invoice number')} · {e(q['vendor_name'] or 'vendor missing')} · {money(q['total'], q['currency'])}</h3>"
                   f"<div class='meta'><span class='file'>{e(q['file'])}</span> · extraction confidence {conf:.2f} · trace <span class='mono'>{e(q['trace_id'])}</span></div>"
                   f"<div class='conf'><i style='width:{conf * 100:.0f}%'></i></div><div>Fields to check: {fields or '—'}</div><ul>{reasons}</ul></div>")
    out.append("</div>")

    out.append("<h2>All invoices</h2><div class='cols'><span>outcome</span><span>file · invoice</span><span>tier</span><span>what happened and why</span><span style='text-align:right'>amount</span><span></span></div>")
    for r in runs:
        res = results.get(r["trace_id"], {})
        label, cls = OUTCOME[r["outcome"]]
        out.append(f"<details class='inv'><summary><span><span class='badge {cls}'>{label}</span></span>"
                   f"<span><span class='file'>{e(r['file'])}</span><br>{e(r['invoice_number'])}</span><span>{e((r['tier'] or '—').upper())}</span>"
                   f"<span class='why'>{e(r['headline'])}</span><span class='amt'>{money(r['total'], r['currency'])}</span><span class='file'>▸</span></summary>")
        out.append("<div class='body'>" + _checks(res) + _approval(res) + _lines(res) + _audit(ledger, r["trace_id"]) + "</div></details>")
    out.append("</main></body></html>")
    return "".join(out)


def _checks(res: dict) -> str:
    flags = res.get("flags", [])
    from invoice_agents.domain import SEVERITY, FlagCode
    rows = "".join(f"<tr><td><span class='badge {SEV[SEVERITY[FlagCode(f['code'])].value]}'>{e(SEVERITY[FlagCode(f['code'])].value)}</span></td>"
                   f"<td class='mono'>{e(f['code'])}</td><td>{e(f['message'])}</td></tr>" for f in flags)
    return f"<div><h4>Checks</h4><table>{rows or '<tr><td>All checks passed.</td></tr>'}</table></div>"


def _approval(res: dict) -> str:
    rows = ""
    for d in res.get("decisions", []):
        changed = f" <span class='changed'>(changed from {e(d['changed_from'])})</span>" if d.get("changed_from") else ""
        rows += f"<tr><td class='mono'>{e(d['actor'])}</td><td><b>{e(d['verdict'])}</b>{changed}</td><td>{e(d['rationale'])}</td></tr>"
    p = res.get("payment")
    pay = (f"<p>Payment <b>{e(p['status'])}</b>: {money(p['amount'], p['currency'])} to {e(p['payee'])}, transfer <span class='mono'>{e(p['transfer_id'])}</span>, "
           f"idempotency key <span class='mono'>{e(p['idempotency_key'][:16])}…</span></p>") if p else "<p>No payment made.</p>"
    notes = "".join(f"<p class='file'>{e(n)}</p>" for n in res.get("notes", []))
    return f"<div><h4>Approval trail ({e((res.get('tier') or '—').upper())} tier)</h4><table>{rows}</table>{pay}{notes}</div>"


def _lines(res: dict) -> str:
    inv = res.get("invoice")
    if not inv:
        return f"<div class='full'><h4>Extracted</h4><p>{e(res.get('error') or 'Document could not be read.')}</p></div>"
    cur = inv.get("currency")
    rows = "".join(f"<tr><td>{e(l['description'])}</td><td class='amt'>{e(l['quantity'])}</td><td class='amt'>{money(l['unit_price'], cur)}</td>"
                   f"<td class='amt'>{money(l['amount'], cur) if l['amount'] else '—'}</td><td>{e(l.get('note') or '')}</td></tr>" for l in inv["line_items"])
    head = (f"Vendor <b>{e(inv['vendor_name'])}</b> · invoice {e(inv['invoice_number'])} · dated {e(inv['invoice_date'])} · due {e(inv['due_date'] or inv['unparsed'].get('due_date'))} · "
            f"{e(inv['payment_terms'] or 'no terms')} · subtotal {money(inv['subtotal'], cur)} · tax {money(inv['tax'], cur)} · total <b>{money(inv['total'], cur)}</b>")
    return f"<div class='full'><h4>Extracted</h4><p>{head}</p><table><tr><th>item</th><th>qty</th><th>unit</th><th>amount</th><th>note</th></tr>{rows}</table></div>"


def _audit(ledger: Ledger, trace_id: str) -> str:
    rows = "".join(f"<tr><td class='mono'>{ev['seq']}</td><td class='mono'>{e(ev['ts'][11:23])}</td><td>{e(ev['stage'])}</td><td class='mono'>{e(ev['actor'])}</td><td>{e(ev['verdict'])}</td></tr>"
                   for ev in ledger.audit_trail(trace_id))
    return (f"<div class='full'><h4>Audit trail · trace <span class='mono'>{e(trace_id)}</span> · replay with "
            f"<span class='mono'>python main.py --replay {e(trace_id)}</span></h4><table><tr><th>#</th><th>time (UTC)</th><th>stage</th><th>actor</th><th>verdict</th></tr>{rows}</table></div>")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state", type=Path, default=ROOT / "var" / "ap_state.db")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--export", type=Path, help="write a static HTML snapshot and exit")
    args = ap.parse_args()
    if not args.state.exists():
        raise SystemExit(f"{args.state} not found. Run: python main.py --invoice_path=data/invoices")
    ledger = Ledger(args.state)
    if args.export:
        args.export.write_text(render(ledger, live=False))
        print(f"Wrote {args.export}")
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = render(ledger, live=True).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    print(f"Dashboard on http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
    HTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
