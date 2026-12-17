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
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from invoice_agents.domain import SEVERITY, FlagCode, Severity
from invoice_agents.domain import money as _money
from invoice_agents.orchestrator import RunResult
from invoice_agents.progress import STEPS, Progress, Step, StepState, progress
from invoice_agents.render import SHORT
from invoice_agents.store import Ledger

ROOT = Path(__file__).resolve().parent
SEVERITY_WORDS = {Severity.BLOCK: "Stops payment", Severity.REVIEW: "Needs a person", Severity.INFO: "Note"}

# Display order is the order of urgency: what needs a person first.
DECISIONS = {
    "held": (
        "Held for review",
        "warn",
        "Nothing was paid. Each card says which team acts next. When that is done, accounts payable pays or "
        "turns down the invoice by hand; this system does not do that last step.",
    ),
    "rejected": ("Rejected", "bad", "Not paid, and should not be paid as sent."),
    "paid": ("Paid", "ok", "Every check passed and the money was sent once."),
}

# The five steps every invoice goes through, as a client reads them.
STEP_NAMES = {
    Step.READ: "Read",
    Step.EXTRACT: "Extract",
    Step.VALIDATE: "Validate",
    Step.APPROVE: "Approve",
    Step.PAY: "Pay",
}
STEP_MEANS = {
    Step.READ: "open the file",
    Step.EXTRACT: "find vendor, items, amounts",
    Step.VALIDATE: "check stock, prices, vendor, math",
    Step.APPROVE: "sign-off by amount",
    Step.PAY: "send the money once",
}
ICON = {StepState.DONE: "✓", StepState.STOPPED: "✕", StepState.NOT_REACHED: ""}

CSS = """
:root{--bg:#f6f5f1;--card:#fff;--ink:#1c1b18;--muted:#625f58;--line:#e3e1da;--ok:#1d6b45;--okbg:#e3f2e9;\
--bad:#a8231a;--badbg:#fbe9e7;
--warn:#8a4b00;--warnbg:#fdf0dc;--who:#2b3a67;--whobg:#eef0f6}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe \
UI",Roboto,sans-serif;background:var(--bg);color:var(--ink)}
header{background:var(--card);border-bottom:1px solid var(--line);padding:22px max(32px,calc((100% - 1060px)/2 + \
32px))}h1{font-size:22px;margin:0}header p{margin:4px 0 0;color:var(--muted)}
main{max-width:1060px;margin:0 auto;padding:24px 32px 60px}
.tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
.tile{display:block;text-decoration:none;color:inherit;background:var(--card);border:1px solid \
var(--line);border-top:5px solid;border-radius:10px;padding:14px 18px}
.tile.warn{border-top-color:var(--warn)}.tile.bad{border-top-color:var(--bad)}.tile.ok{border-top-color:var(--ok)}
.tile .n{font-size:30px;font-weight:700;line-height:1.1}.tile .l{font-weight:600}.tile \
.s{color:var(--muted);font-size:13px}
.tile.warn .n{color:var(--warn)}.tile.bad .n{color:var(--bad)}.tile.ok .n{color:var(--ok)}
h2{font-size:18px;margin:34px 0 4px}h2 small{font-weight:400;color:var(--muted);font-size:14px}.lead{margin:0 0 \
12px;color:var(--muted)}
.inv{background:var(--card);border:1px solid var(--line);border-left:5px solid;border-radius:10px;padding:14px \
18px;margin-bottom:12px}
.inv.warn{border-left-color:var(--warn)}.inv.bad{border-left-color:var(--bad)}.inv.ok{border-left-color:var(--ok)}
.inv.copy{padding:10px 16px;background:#faf9f6}
.top{display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}.top h3{margin:0;font-size:16px;flex:1}.top \
.amt{font-weight:700;font-size:16px;font-variant-numeric:tabular-nums}
.badge{display:inline-block;padding:2px \
10px;border-radius:999px;font-weight:700;font-size:12px;letter-spacing:.02em;white-space:nowrap}
.badge.ok{background:var(--okbg);color:var(--ok)}.badge.bad{background:var(--badbg);color:var(--bad)}\
.badge.warn{background:var(--warnbg);color:var(--warn)}
dl.facts{display:grid;grid-template-columns:110px 1fr;gap:6px 12px;margin:10px 0 0}dl.facts \
dt{font-weight:700;color:var(--muted)}dl.facts dd{margin:0}
dl.facts ul,dl.facts ol{margin:0;padding-left:20px}dl.facts li{margin-bottom:2px}
.who{display:inline-block;background:var(--whobg);color:var(--who);border-radius:4px;padding:0 \
7px;font-size:12px;font-weight:700;margin-right:6px;white-space:nowrap}
.file{color:var(--muted);font-size:13px;margin-top:8px}
details{margin-top:6px}summary{cursor:pointer;color:var(--muted);font-size:13px}
.detail{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:10px}.detail .full{grid-column:1/-1}.detail \
h4{margin:0 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:left;padding:4px 6px;border-bottom:1px solid \
var(--line);vertical-align:top}th{color:var(--muted);font-weight:500}
.num{text-align:right;font-variant-numeric:tabular-nums}.mono{font:12px ui-monospace,SFMono-Regular,Menlo,monospace}
.steps{display:grid;grid-template-columns:repeat(5,1fr) 1.15fr;margin:12px 0 2px;align-items:start}
.step{position:relative;text-align:center;padding:0 6px}
.step:before{content:"";position:absolute;top:11px;left:-50%;width:100%;height:3px;background:var(--line);z-index:0}
.step:first-child:before{display:none}.step.done:before,.step.stopped:before{background:var(--ok)}
.dot{position:relative;z-index:1;display:flex;margin:0 \
auto;width:24px;height:24px;border-radius:50%;align-items:center;justify-content:center;font:800 13px/1 \
system-ui,sans-serif;
border:3px solid var(--line);background:var(--card);color:#fff}
.done .dot{background:var(--ok);border-color:var(--ok)}.stopped \
.dot{background:var(--warn);border-color:var(--warn)}.rejected .stopped \
.dot{background:var(--bad);border-color:var(--bad)}
.step .nm{font-weight:700;font-size:13px;margin-top:3px}.step \
.note{font-size:12px;color:var(--muted);line-height:1.3;margin-top:1px}
.step.stopped .note{color:var(--warn);font-weight:700}.rejected .step.stopped .note{color:var(--bad)}.step.not_reached \
.nm,.step.not_reached .note{color:#a19e96}
.nextcell{border-left:1px solid var(--line);padding:0 0 0 12px;font-size:13px}.nextcell \
.l{color:var(--muted);font-size:12px;display:block}
.queue{background:var(--card);border:1px solid var(--line);border-radius:10px;font-size:13px;overflow:hidden}
.queue th{background:#f1efe9;font-size:11.5px;text-transform:uppercase;letter-spacing:.03em;padding:7px 8px}.queue \
td{padding:7px 8px;vertical-align:middle}
.queue tr:hover td{background:#faf9f6}.queue a{color:inherit;text-decoration:none}.queue a \
b{text-decoration:underline;text-decoration-color:var(--line)}
.queue .c{text-align:center;width:54px;padding-left:2px;padding-right:2px}.queue \
.f{color:var(--muted);font-size:12px}.queue .why{min-width:200px}.queue .why b{display:block}
.ic{display:inline-flex;width:20px;height:20px;border-radius:50%;align-items:center;justify-content:center;\
color:#fff;font:800 11px/1 system-ui,sans-serif;border:2px solid var(--line)}
.ic.done{background:var(--ok);border-color:var(--ok)}.ic.stopped{background:var(--warn);border-color:var(--warn)}\
.rejected .ic.stopped{background:var(--bad);border-color:var(--bad)}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;color:var(--muted);margin:0 0 10px}.legend \
span{display:inline-flex;gap:6px;align-items:center}
footer{color:var(--muted);font-size:13px;margin-top:40px}
@media (max-width:720px){.tiles{grid-template-columns:1fr}.steps{grid-template-columns:repeat(5,1fr)}\
.nextcell{grid-column:1/-1;border:0;padding:8px 0 0}
.step .note{display:none}.queue .f,.queue .why{display:none}.detail{grid-template-columns:1fr}\
dl.facts{grid-template-columns:1fr}main,header{padding-left:16px;padding-right:16px}}
"""


def e(s) -> str:
    return html.escape(str(s)) if s not in (None, "") else "—"


def money(amount, currency) -> str:
    return "—" if amount in (None, "") else _money(amount, currency)


def _copy_of(res: dict) -> str | None:
    return next(
        (f["evidence"].get("prior_file") for f in res.get("flags", []) if f["code"] == FlagCode.DUPLICATE_INVOICE), None
    )


def render(ledger: Ledger, run_log: str | None = None, batch: list[str] | None = None) -> str:
    """The whole ledger, or only the decisions one run covered (batch: its trace ids)."""
    rows = ledger.runs()
    # a retryable hold that a later run of the same file decided again is history, not a decision
    retried = {
        r["trace_id"]
        for i, r in enumerate(rows)
        if r["retryable"] and any(x["file"] == r["file"] and x["outcome"] for x in rows[i + 1 :])
    }
    runs = [
        (r, json.loads(r["result_json"]) if r["result_json"] else {})
        for r in rows
        if r["outcome"] and r["trace_id"] not in retried and (batch is None or r["trace_id"] in batch)
    ]
    steps = {
        r["trace_id"]: progress(
            RunResult.model_validate(res), [ev["stage"] for ev in ledger.audit_trail(r["trace_id"])]
        )
        for r, res in runs
    }
    files = {r["file"] for r, _ in runs}
    by_decision: dict[str, list] = defaultdict(list)
    for r, res in runs:
        by_decision[r["outcome"]].append((r, res))
    later: dict[str, list] = defaultdict(list)  # earlier file -> later files that revise or may repeat it
    for r, res in runs:
        for f in res.get("flags", []):
            kind = {
                FlagCode.REVISED_INVOICE: "a revision",
                FlagCode.POSSIBLE_DUPLICATE: "a possible repeat",
                FlagCode.DUPLICATE_INVOICE: "a duplicate copy",
            }.get(f["code"])
            if kind and f["evidence"].get("prior_file") in files:
                later[f["evidence"]["prior_file"]].append((r["file"], kind, r["outcome"]))
    count = {k: sum(r["outcome"] == k for r, _ in runs) for k in DECISIONS}
    paid_by_ccy: dict[str, Decimal] = defaultdict(Decimal)
    for r, res in runs:
        if r["outcome"] == "paid":
            paid_by_ccy[res["payment"]["currency"]] += Decimal(res["payment"]["amount"])
    paid_total = ", ".join(money(v, k) for k, v in paid_by_ccy.items()) or "$0.00"
    n_copies = sum(_copy_of(res) is not None for _, res in runs)
    sub = {
        "held": "a team must act before anything is paid",
        "rejected": "not paid" + (f"; {n_copies} are duplicate copies" if n_copies else ""),
        "paid": f"{paid_total} sent",
    }
    when = (
        datetime.fromisoformat(runs[-1][0]["finished_at"]).astimezone().strftime("%B %-d, %Y at %-I:%M %p")
        if runs
        else None
    )
    intro = (
        f"{len(runs)} invoice files checked on {when}."
        + (f" {n_copies} of them are duplicate copies of another file and were not paid again." if n_copies else "")
        if runs
        else "Nothing has been checked yet."
    )

    out = [
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'>"
        f"<title>Invoice results</title><style>{CSS}</style></head><body>",
        f"<header><h1>Invoice results</h1><p>{e(intro)} Each card says what was decided, why, and what happens "
        "next.</p></header><main>",
        "<div class='tiles'>",
    ]
    for key, (label, cls, _) in DECISIONS.items():
        out.append(
            f"<a class='tile {cls}' href='#{key}' data-testid='tile-{key}'><div class='n'>{count[key]}</div>"
            f"<div class='l'>{e(label)}</div><div class='s'>{e(sub[key])}</div></a>"
        )
    out.append("</div>")
    if runs:
        out.append(_queue([(r, res, steps[r["trace_id"]]) for key in DECISIONS for r, res in by_decision[key]], later))
    if not runs:
        out.append(
            "<p data-testid='empty'>No invoice files were found, so nothing was checked and nothing was paid. "
            "Put invoice files (PDF, text, JSON, CSV or XML) in the folder and run it again.</p>"
        )
    for key, (label, _cls, meaning) in DECISIONS.items():
        items = by_decision[key]
        if not runs:
            break
        out.append(f"<h2 id='{key}'>{e(label)} <small>({len(items)})</small></h2><p class='lead'>{e(meaning)}</p>")
        if not items:
            out.append("<p>None.</p>")
        for r, res in items:
            p = steps[r["trace_id"]]
            out.append(
                _copy_card(ledger, r, res, p) if _copy_of(res) else _card(ledger, r, res, p, later.get(r["file"], []))
            )
    source = (
        f"<a href='{e(run_log)}'>the output of the run that made it</a>"
        if run_log
        else "the output of <span class='mono'>./run.sh</span>"
    )
    out.append(
        f"<footer><b>For the people who run this system.</b> The page shows the decisions recorded in <span "
        f"class='mono'>var/ap_state.db</span>; see {source}. "
        "To recheck one decision from its audit trail, run <span class='mono'>python main.py --replay "
        "&lt;trace&gt;</span> "
        "with the trace shown in that invoice's details.</footer></main></body></html>"
    )
    return "".join(out)


def _anchor(file: str) -> str:
    return "card-" + "".join(c if c.isalnum() or c in "-_." else "-" for c in file)


def _who_next(res: dict) -> str:
    return (res.get("next_steps") or [{"who": "No one"}])[0]["who"]


def _stopped_why(res: dict) -> str:
    """The stopped step's reason in a few words: the rules that decided it, or the approver's or payment's own words."""
    deciding = {Severity.BLOCK} if res["outcome"] == "rejected" else {Severity.REVIEW, Severity.BLOCK}
    short = list(
        dict.fromkeys(
            SHORT[FlagCode(f["code"])] for f in res.get("flags", []) if SEVERITY[FlagCode(f["code"])] in deciding
        )
    )
    if short:
        text = ", ".join(short)
        return text[0].upper() + text[1:]
    return (res.get("reasons") or [""])[0]


def _step_note(step: Step, state: StepState, res: dict) -> str:
    inv, flags, pay = res.get("invoice") or {}, res.get("flags", []), res.get("payment")
    if state is StepState.NOT_REACHED:
        return "not reached"
    if state is StepState.STOPPED:
        return _stopped_why(res)
    last = (res.get("decisions") or [{}])[-1].get("actor", "")
    return {
        Step.READ: f"read the {res.get('kind') or 'file'}",
        Step.EXTRACT: f"{_lines(len(inv.get('line_items', [])))}, {money(inv.get('total'), inv.get('currency'))}"
        if inv
        else "",
        Step.VALIDATE: "every check passed"
        if not flags
        else f"passed, {len(flags)} note{'s' if len(flags) > 1 else ''}",
        Step.APPROVE: "automatic, under $5,000"
        if last == "policy:auto-approve"
        else f"{(res.get('tier') or '').upper()} sign-off rule, no person"
        if last.endswith("-rules")
        else "AI approver and critic",
        Step.PAY: f"sent {money(pay['amount'], pay['currency'])}" if pay else "",
    }[step]


def _lines(n: int) -> str:
    return f"{n} item line{'' if n == 1 else 's'}"


def _pipeline(res: dict, p: Progress) -> str:
    """The five steps on one card, then who acts next."""
    cells = "".join(
        f"<div class='step {p.state(s)}' data-step='{s}' data-state='{p.state(s)}' title='{STEP_NAMES[s]}: "
        f"{STEP_MEANS[s]}'>"
        f"<span class='dot'>{ICON[p.state(s)]}</span><div class='nm'>{STEP_NAMES[s]}</div>"
        f"<div "
        f"class='note'{' data-testid=step-why' if p.state(s) is StepState.STOPPED else ''}>"
        f"{e(_step_note(s, p.state(s), res))}</div></div>"
        for s in STEPS
    )
    where = "Done" if p.stopped_at is None else f"Stopped at {STEP_NAMES[p.stopped_at]}"
    who = _who_next(res)
    nxt = "No one: nothing to do" if who == "No one" else f"<span class='who'>{e(who)}</span>"
    return (
        f"<div class='steps' data-testid='pipeline' data-stopped='{p.stopped_at or ''}' aria-label='{where}'>{cells}"
        f"<div class='nextcell'><span class='l'>Who acts next</span><span "
        f"data-testid='who-next'>{nxt}</span></div></div>"
    )


def _queue(rows: list, later: dict) -> str:
    """Every invoice in one table, in the same order as the cards.

    Each row shows its five steps, where it stopped and why, and who acts next."""
    head = "".join(f"<th class='c' title='{STEP_MEANS[s]}'>{STEP_NAMES[s]}</th>" for s in STEPS)
    body = []
    for r, res, p in rows:
        label, cls, _ = DECISIONS[r["outcome"]]
        inv = res.get("invoice") or {}
        name = inv.get("vendor_name") or ("Duplicate copy" if _copy_of(res) else "(no sender printed)")
        icons = "".join(
            f"<td class='c'><span class='ic {p.state(s)}' title='{STEP_NAMES[s]}: "
            f"{p.state(s).replace('_', ' ')}'>{ICON[p.state(s)]}</span></td>"
            for s in STEPS
        )
        copy_of = _copy_of(res)
        why = (
            (
                f"<b>{STEP_NAMES[p.stopped_at]}</b>"
                + (f"Duplicate copy of {e(copy_of)}" if copy_of else e(_stopped_why(res)))
            )
            if p.stopped_at
            else "Paid, every step done"
        )
        why += "".join(
            f"<div class='f' data-testid='related'>{e(f)} is {kind} of this file</div>"
            for f, kind, _ in later.get(r["file"], [])
        )
        why += "".join(
            f"<div class='f' data-testid='related'>{verb} {e(f['evidence']['prior_file'])}</div>"
            for f in res.get("flags", [])
            for code, verb in ((FlagCode.REVISED_INVOICE, "Revises"), (FlagCode.POSSIBLE_DUPLICATE, "May repeat"))
            if f["code"] == code and f["evidence"].get("prior_file")
        )
        who = _who_next(res)
        body.append(
            f"<tr class='{r['outcome']}' data-file='{e(r['file'])}'><td><a "
            f"href='#{_anchor(r['file'])}'><b>{e(name)}</b><div class='f'>{e(r['file'])}</div></a></td>"
            f"<td><span class='badge {cls}'>{e(label)}</span></td><td "
            f"class='num'>{money(r['total'], r['currency'])}</td>{icons}"
            f"<td "
            f"class='why'>{why}</td><td>{'No one' if who == 'No one' else f'<span class=who>{e(who)}</span>'}</td></tr>"
        )
    return (
        "<h2 id='queue'>Every invoice, step by step</h2>"
        "<p class='lead'>Each invoice goes through five steps: read the file, extract the details, validate them "
        "against inventory and the vendor list, "
        "approve by amount, and pay. A cross marks the step that stopped it. Click a row for the full story.</p>"
        "<div class='legend'><span><span class='ic done'>✓</span>done</span><span class='held'><span class='ic "
        "stopped'>✕</span>stopped, held for a person</span>"
        "<span class='rejected'><span class='ic stopped'>✕</span>stopped, rejected</span><span><span "
        "class='ic'></span>not reached</span></div>"
        f"<table class='queue' data-testid='queue'><tr><th>Invoice</th><th>Decision</th><th "
        f"class='num'>Amount</th>{head}<th>Stopped at, because</th><th>Who acts next</th></tr>"
        + "".join(body)
        + "</table>"
    )


def _steps(res: dict) -> str:
    return "".join(f"<li><span class='who'>{e(s['who'])}</span>{e(s['what'])}</li>" for s in res.get("next_steps", []))


def _money_line(res: dict) -> str:
    p = res.get("payment")
    return (
        f"Paid {money(p['amount'], p['currency'])} to {e(p['payee'])} (transfer {e(p['transfer_id'])})"
        if p
        else "Not paid"
    )


def _details(ledger: Ledger, r, res: dict) -> str:
    inv = res.get("invoice") or {}
    return (
        f"<details><summary>Show what was read and checked</summary><div "
        f"class='detail'>{_read(inv, res)}{_checks(res)}{_approval(res)}"
        f"{_audit(ledger, r['trace_id'])}</div></details>"
    )


def _card(ledger: Ledger, r, res: dict, p: Progress, later: Sequence = ()) -> str:
    label, cls, _ = DECISIONS[r["outcome"]]
    inv = res.get("invoice") or {}
    vendor = (
        e(inv.get("vendor_name")) if inv.get("vendor_name") else "<i>(no sender printed)</i>"
    )  # as printed: a look-alike name must not borrow the approved one
    number = inv.get("invoice_number") or "no invoice number"
    reasons = "".join(f"<li>{e(x)}</li>" for x in res.get("reasons", []))
    also = res.get("also_found", [])
    notes = [
        f["message"].rstrip(".") + "." for f in res.get("flags", []) if SEVERITY[FlagCode(f["code"])] is Severity.INFO
    ]
    return (
        f"<article class='inv {cls} {r['outcome']}' id='{_anchor(r['file'])}' data-file='{e(r['file'])}' "
        f"data-decision='{e(r['outcome'])}'>"
        f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>{vendor} · "
        f"{e(number)}</h3>"
        f"<span class='amt'>{money(r['total'], r['currency'])}</span></div>{_pipeline(res, p)}"
        f"<dl class='facts'><dt>Money</dt><dd data-testid='money'>{_money_line(res)}</dd>"
        f"<dt>Why</dt><dd><ul data-testid='reason'>{reasons}</ul></dd>"
        + (f"<dt>Also found</dt><dd><ul>{''.join(f'<li>{e(x)}</li>' for x in also)}</ul></dd>" if also else "")
        + f"<dt>Next step</dt><dd><ol data-testid='next'>{_steps(res)}</ol></dd>"
        + (f"<dt>Good to know</dt><dd>{e(' '.join(notes))}</dd>" if notes else "")
        + "".join(
            f"<dt>See also</dt><dd>{e(f)} is {kind} of this invoice and is {DECISIONS[o][0].lower()}.</dd>"
            for f, kind, o in later
        )
        + f"</dl><div class='file'>File {e(r['file'])}</div>{_details(ledger, r, res)}</article>"
    )


def _copy_card(ledger: Ledger, r, res: dict, p: Progress) -> str:
    label, cls, _ = DECISIONS[r["outcome"]]
    return (
        f"<section class='inv copy {cls} {r['outcome']}' id='{_anchor(r['file'])}' data-file='{e(r['file'])}' "
        f"data-decision='{e(r['outcome'])}'>"
        f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>Duplicate copy of "
        f"{e(_copy_of(res))}</h3></div>{_pipeline(res, p)}"
        f"<dl class='facts'><dt>Money</dt><dd data-testid='money'>{_money_line(res)}</dd>"
        f"<dt>Why</dt><dd><ul "
        f"data-testid='reason'>{''.join(f'<li>{e(x)}</li>' for x in res.get('reasons', []))}</ul></dd>"
        f"<dt>Next step</dt><dd><ol data-testid='next'>{_steps(res)}</ol></dd></dl><div class='file'>File "
        f"{e(r['file'])}</div>{_details(ledger, r, res)}</section>"
    )


def _read(inv: dict, res: dict) -> str:
    if not inv:
        return (
            f"<div class='full'><h4>What was "
            f"read</h4><p>{e(res.get('error') or 'The file could not be read.')}</p></div>"
        )
    cur = inv.get("currency")
    lines = "".join(
        f"<tr><td>{e(li['description'])}</td><td class='num'>{e(li['quantity'])}</td><td "
        f"class='num'>{money(li['unit_price'], cur)}</td>"
        f"<td>{e(li.get('note'))}</td></tr>"
        for li in inv["line_items"]
    )
    due = inv.get("due_date") or inv.get("unparsed", {}).get("due_date")
    facts = [
        ("Vendor as printed", inv.get("vendor_name")),
        ("Invoice number", inv.get("invoice_number")),
        ("Invoice date", inv.get("invoice_date")),
        ("Due date", due),
        ("Payment terms", inv.get("payment_terms")),
        ("Subtotal", money(inv.get("subtotal"), cur)),
        ("Tax", money(inv.get("tax"), cur)),
        ("Shipping", money(inv.get("shipping"), cur)),
        ("Total", money(inv.get("total"), cur)),
    ]
    return (
        "<div class='full'><h4>What was read from the invoice</h4><table>"
        + "".join(f"<tr><th>{k}</th><td>{e(v)}</td></tr>" for k, v in facts)
        + f"</table><table><tr><th>Item</th><th class='num'>Qty</th><th class='num'>Unit "
        f"price</th><th>Note</th></tr>{lines}</table></div>"
    )


def _checks(res: dict) -> str:
    flags = res.get("flags", [])
    rows = "".join(
        f"<tr "
        f"data-rule='{e(f['code'])}'><td>{SEVERITY_WORDS[SEVERITY[FlagCode(f['code'])]]}</td>"
        f"<td>{e(f['message'])}</td></tr>"
        for f in flags
    )
    return (
        f"<div><h4>Checks that raised "
        f"something</h4><table>{rows or '<tr><td>None. Every check passed.</td></tr>'}</table></div>"
    )


def _approval(res: dict) -> str:
    rows = "".join(
        f"<tr><td class='mono'>{e(d['actor'])}</td><td>{e(d['verdict'])}</td><td>{e(d['rationale'])}</td></tr>"
        for d in res.get("decisions", [])
    )
    p = res.get("payment")
    pay = (
        f"<p>Paid {money(p['amount'], p['currency'])} to {e(p['payee'])}, transfer <span "
        f"class='mono'>{e(p['transfer_id'])}</span>.</p>"
        if p
        else "<p>No payment was made.</p>"
    )
    return f"<div><h4>Approval</h4><table>{rows}</table>{pay}</div>"


def _audit(ledger: Ledger, trace_id: str) -> str:
    rows = "".join(
        f"<tr><td class='mono'>{e(ev['ts'][11:19])}</td><td>{e(ev['stage'])}</td><td "
        f"class='mono'>{e(ev['actor'])}</td><td>{e(ev['verdict'])}</td></tr>"
        for ev in ledger.audit_trail(trace_id)
    )
    return (
        f"<div class='full'><h4>Audit trail · trace <span class='mono'>{e(trace_id)}</span></h4>"
        f"<p>Recheck this decision: <span class='mono'>python main.py --replay {e(trace_id)}</span></p>"
        f"<table><tr><th>Time (UTC)</th><th>Step</th><th>By</th><th>Result</th></tr>{rows}</table></div>"
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state", type=Path, default=ROOT / "var" / "ap_state.db")
    ap.add_argument(
        "--batch", type=Path, help="show only the decisions listed in this file (main.py writes var/last_batch.json)"
    )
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
