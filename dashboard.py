"""Write the results dashboard: one static HTML page that shows every invoice's decision, the reason,
and what a person does next. It reads the ledger only, needs no server, and loads nothing from the internet.

  python dashboard.py                      write var/dashboard.html
  python dashboard.py --export out.html    write it somewhere else
  python dashboard.py --serve              the same page on 127.0.0.1, where a person pays or rejects held invoices
"""

from __future__ import annotations

import argparse
import html
import json
import os
import secrets
import threading
import webbrowser
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from invoice_agents.domain import SEVERITY, FlagCode, Severity
from invoice_agents.domain import money as _money
from invoice_agents.orchestrator import RunResult
from invoice_agents.progress import STEPS, Progress, Step, StepState, progress
from invoice_agents.render import SHORT
from invoice_agents.resolve import (
    Action,
    AlreadyResolved,
    Preview,
    ResolveRefused,
    clean,
    payment_preview,
    resolve,
    second_approver_reason,
)
from invoice_agents.store import Ledger, LedgerBusy

ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 8765
REVIEW_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
SEVERITY_WORDS = {Severity.BLOCK: "Stops payment", Severity.REVIEW: "Needs a person", Severity.INFO: "Note"}

# Display order is the order of urgency: what needs a person first.
DECISIONS = {
    "held": (
        "Held for review",
        "warn",
        "Nothing was paid, and the system never pays a held invoice by itself. Each card says which team acts next. "
        "When that is done, a person answers it on the review page: pay it, or reject it.",
    ),
    "answered": (
        "Answered by a person",
        "done",
        "A person paid or rejected these, and their name and reason are kept.",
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
# What a person's answer to a held invoice is called on the page: (badge, style, what happened).
ANSWERS = {
    "paid": ("Paid after review", "ok"),
    "rejected": ("Rejected after review", "bad"),
    "superseded": ("Closed, other version stands", "done"),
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
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px}
.tile{display:block;text-decoration:none;color:inherit;background:var(--card);border:1px solid \
var(--line);border-top:5px solid;border-radius:10px;padding:14px 18px}
.tile.done{border-top-color:#8d8a82}.tile.done .n{color:#55524b}
.tile.warn{border-top-color:var(--warn)}.tile.bad{border-top-color:var(--bad)}.tile.ok{border-top-color:var(--ok)}
.tile .n{font-size:30px;font-weight:700;line-height:1.1}.tile .l{font-weight:600}.tile \
.s{color:var(--muted);font-size:13px}
.tile.warn .n{color:var(--warn)}.tile.bad .n{color:var(--bad)}.tile.ok .n{color:var(--ok)}
h2{font-size:18px;margin:34px 0 4px}h2 small{font-weight:400;color:var(--muted);font-size:14px}.lead{margin:0 0 \
12px;color:var(--muted)}
.inv{background:var(--card);border:1px solid var(--line);border-left:5px solid;border-radius:10px;padding:14px \
18px;margin-bottom:12px}
.inv.done{border-left-color:#8d8a82}.badge.done{background:#ecebe6;color:#55524b}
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
.queue th{background:#f1efe9;font-size:11.5px;text-transform:uppercase;letter-spacing:.03em;padding:7px 6px}.queue \
td{padding:7px 6px;vertical-align:middle}
.queue tr:hover td{background:#faf9f6}.queue a{color:inherit;text-decoration:none}.queue a \
b{text-decoration:underline;text-decoration-color:var(--line)}
.queue .c{text-align:center;width:40px;padding-left:2px;padding-right:2px}.queue \
.f{color:var(--muted);font-size:12px}.queue .why{min-width:120px}.queue .badge{white-space:normal}\
.queue .why b{display:block}
.ic{display:inline-flex;width:20px;height:20px;border-radius:50%;align-items:center;justify-content:center;\
color:#fff;font:800 11px/1 system-ui,sans-serif;border:2px solid var(--line)}
.ic.done{background:var(--ok);border-color:var(--ok)}.ic.stopped{background:var(--warn);border-color:var(--warn)}\
.rejected .ic.stopped{background:var(--bad);border-color:var(--bad)}
.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;color:var(--muted);margin:0 0 10px}.legend \
span{display:inline-flex;gap:6px;align-items:center}
.flash{background:var(--okbg);border:1px solid var(--ok);border-radius:8px;padding:10px 14px;margin:0 0 16px}
.flash.bad{background:var(--badbg);border-color:var(--bad)}
.act{margin-top:12px;padding:12px 14px;border:1px solid var(--line);border-radius:8px;background:#fbfaf7}
.act h4{margin:0 0 8px;font-size:13px}.act label{display:block;font-weight:600;font-size:13px;margin:0 0 8px}
.act input,.act textarea{display:block;width:100%;max-width:520px;font:inherit;padding:6px 8px;border:1px solid \
#b9b6ad;border-radius:6px;margin-top:3px}.act textarea{min-height:56px}
.btns{display:flex;gap:10px;flex-wrap:wrap}.btn{font:inherit;font-weight:700;padding:8px 16px;border-radius:8px;\
border:1px solid var(--ok);background:var(--ok);color:#fff;cursor:pointer}
.btn.no{background:#fff;color:var(--bad);border-color:var(--bad)}.btn.go{background:var(--ok)}
.btn.plain{background:#fff;color:var(--ink);border-color:#b9b6ad}.btn:disabled{opacity:.5;cursor:wait}
.howto{margin-top:12px;padding:10px 14px;border-radius:8px;background:var(--whobg);color:var(--who);font-size:13px}
.confirm{max-width:560px;margin:40px auto;background:var(--card);border:1px solid var(--line);border-radius:10px;\
padding:20px 24px}.confirm h1{font-size:19px}.confirm .big{font-size:22px;font-weight:700}
.confirm h2{font-size:14px;margin:14px 0 4px}.confirm ul{margin:0 0 12px;padding-left:20px}.confirm .act{margin-top:8px}
[hidden]{display:none!important}
.filters{display:flex;gap:14px;flex-wrap:wrap;align-items:end;margin:22px 0 0;padding:12px 14px;background:var(--card);\
border:1px solid var(--line);border-radius:10px}.filters label{display:flex;flex-direction:column;font-weight:600;\
font-size:12px;gap:3px}.filters select{font:inherit;font-weight:400;font-size:14px;padding:5px 8px;border:1px solid \
#b9b6ad;border-radius:6px;background:#fff}.filters .count{color:var(--muted);font-size:13px;margin-left:auto}
details.tech{margin-top:10px;border-top:1px dashed var(--line);padding-top:8px}.queue .due{min-width:84px}
footer{color:var(--muted);font-size:13px;margin-top:40px}
@media (max-width:720px){.tiles{grid-template-columns:1fr}.steps{grid-template-columns:repeat(5,1fr)}\
.nextcell{grid-column:1/-1;border:0;padding:8px 0 0}
.step .note{display:none}.detail{grid-template-columns:1fr}\
dl.facts{grid-template-columns:1fr}main,header{padding-left:16px;padding-right:16px}
.queue,.queue tbody,.queue tr,.queue td{display:block;width:auto}.queue tr.head,.queue td.c{display:none}
.queue tr{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 12px;margin-bottom:8px}
.queue td{border:0;padding:2px 0;text-align:left}.queue td.num{font-weight:700}.queue td.due:before{content:"Due: ";\
color:var(--muted)}.queue td.why:before{content:"Because: ";color:var(--muted)}
.detail table{display:block;overflow-x:auto}.detail,.facts dd,.top h3,.confirm{overflow-wrap:anywhere}
.filters{flex-direction:column;align-items:stretch}.filters .count{margin-left:0}}
"""


def e(s) -> str:
    return html.escape(str(s)) if s not in (None, "") else "—"


def money(amount, currency) -> str:
    return "—" if amount in (None, "") else _money(amount, currency)


def _copy_of(res: dict) -> str | None:
    return next(
        (f["evidence"].get("prior_file") for f in res.get("flags", []) if f["code"] == FlagCode.DUPLICATE_INVOICE), None
    )


@dataclass(frozen=True)
class Live:
    """The page served by --serve: buttons on held cards. `token` goes in every form; `flash` is the trace id of the
    invoice answered a moment ago."""

    token: str
    flash: str | None = None


def _view(r, answers: dict) -> str:
    """Which group a run belongs to on the page: its decision, or 'answered' once a person has answered a hold."""
    return "answered" if r["trace_id"] in answers else r["outcome"]


def _badge(r, answers: dict) -> tuple[str, str]:
    a = answers.get(r["trace_id"])
    return ANSWERS[a["decision"]] if a else DECISIONS[r["outcome"]][:2]


def render(
    ledger: Ledger,
    run_log: str | None = None,
    batch: list[str] | None = None,
    live: Live | None = None,
    today: date | None = None,
) -> str:
    """The whole ledger, or only the decisions one run covered (batch: its trace ids).

    Without `live` it is the static page ./run.sh writes; with it, held cards carry the form that answers them."""
    today = today or date.today()
    answers = {a["trace_id"]: a for a in ledger.resolutions()}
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
        by_decision[_view(r, answers)].append((r, res))
    later: dict[str, list] = defaultdict(list)  # earlier file -> later files that revise or may repeat it
    for r, res in runs:
        for f in res.get("flags", []):
            kind = {
                FlagCode.REVISED_INVOICE: "a revision",
                FlagCode.POSSIBLE_DUPLICATE: "a possible repeat",
                FlagCode.DUPLICATE_INVOICE: "a duplicate copy",
            }.get(f["code"])
            if kind and f["evidence"].get("prior_file") in files:
                later[f["evidence"]["prior_file"]].append((r["file"], kind, _badge(r, answers)[0].lower()))
    count = {k: len(by_decision[k]) for k in DECISIONS}
    paid_by_ccy: dict[str, Decimal] = defaultdict(Decimal)
    for r, res in runs:
        if r["outcome"] == "paid":
            paid_by_ccy[res["payment"]["currency"]] += Decimal(res["payment"]["amount"])
    paid_total = ", ".join(money(v, k) for k, v in paid_by_ccy.items()) or "$0.00"
    n_copies = sum(_copy_of(res) is not None for _, res in runs)
    by_hand = [a for r, _ in runs if (a := answers.get(r["trace_id"])) and a["decision"] == "paid"]
    hand_ccy: dict[str, Decimal] = defaultdict(Decimal)
    for a in by_hand:
        hand_ccy[a["currency"]] += Decimal(a["amount"])
    sub = {
        "held": "a team must act before anything is paid",
        "answered": ", ".join(money(v, k) + " paid" for k, v in hand_ccy.items()) or "nothing was paid",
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

    flash = _flash(answers.get(live.flash)) if live and live.flash else ""
    out = [
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'>"
        f"<title>Invoice results</title><style>{CSS}</style></head><body>",
        f"<header><h1>Invoice results</h1><p>{e(intro)} Each card says what was decided, why, and what happens "
        "next.</p></header><main>",
        flash,
        "<div class='tiles'>",
    ]
    for key, (label, cls, _) in DECISIONS.items():
        if key == "answered" and not count[key]:
            continue
        out.append(
            f"<a class='tile {cls}' href='#{key}' data-testid='tile-{key}'><div class='n'>{count[key]}</div>"
            f"<div class='l'>{e(label)}</div><div class='s'>{e(sub[key])}</div></a>"
        )
    out.append("</div>")
    if runs:
        out.append(_filters(runs, by_decision, answers))
        out.append(
            _queue(
                [(r, res, steps[r["trace_id"]]) for key in DECISIONS for r, res in by_decision[key]],
                later,
                answers,
                today,
            )
        )
    if not runs:
        out.append(
            "<p data-testid='empty'>No invoice files were found, so nothing was checked and nothing was paid. "
            "Put invoice files (PDF, text, JSON, CSV or XML) in the folder and run it again.</p>"
        )
    for key, (label, _cls, meaning) in DECISIONS.items():
        items = by_decision[key]
        if not runs:
            break
        if key == "answered" and not items:
            continue
        out.append(
            f"<h2 id='{key}' data-group='{key}'>{e(label)} <small>({len(items)})</small></h2>"
            f"<p class='lead' data-group='{key}'>{e(meaning)}</p>"
        )
        if not items:
            out.append("<p>None.</p>")
        for r, res in items:
            p = steps[r["trace_id"]]
            out.append(
                _copy_card(ledger, r, res, p, answers)
                if _copy_of(res)
                else _card(ledger, r, res, p, later.get(r["file"], []), answers, live, today)
            )
    source = (
        f"<a href='{e(run_log)}'>the output of the run that made it</a>"
        if run_log
        else "the output of <span class='mono'>./run.sh</span>"
    )
    out.append(
        f"<footer><b>For the people who run this system.</b> The page shows the decisions recorded in <span "
        f"class='mono'>var/ap_state.db</span>; see {source}. "
        "Each card's Technical details hold the codes, the audit trail and how to recheck the decision."
        f"</footer></main>{f'<script>{FILTER_JS}</script>' if runs else ''}</body></html>"
    )
    return "".join(out)


def _team(r, res: dict, answers: dict) -> str:
    return "No one" if r["trace_id"] in answers else _who_next(res)


def _tags(r, res: dict, answers: dict) -> str:
    """What the filter reads off a row or a card: its group and the team that acts next."""
    return f"data-view='{_view(r, answers)}' data-team='{e(_team(r, res, answers))}'"


def _due_date(res: dict) -> date | None:
    try:
        return date.fromisoformat(str((res.get("invoice") or {}).get("due_date")))
    except ValueError:
        return None


def _due_words(res: dict, today: date, waiting: bool) -> str:
    """The due date, and for an invoice still waiting on someone how far off or late that is."""
    due = _due_date(res)
    if due is None:
        return "No due date"
    text = f"{due:%b} {due.day}, {due.year}"
    days = (due - today).days
    if not waiting:
        return text
    if days > 0:
        return f"{text} (due in {days} day{'s' if days != 1 else ''})"
    if days < 0:
        return f"{text} ({-days} day{'s' if days != -1 else ''} overdue)"
    return f"{text} (due today)"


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


def _answered_steps(res: dict, p: Progress, answer) -> dict[Step, tuple[StepState, str]]:
    """Each step's state and note. After a person answers a held invoice, the steps it was held before show what
    the person did: the hold becomes history, and approve (and pay) are theirs."""
    steps = {s: (p.state(s), _step_note(s, p.state(s), res)) for s in STEPS}
    if answer is None or p.stopped_at is None:
        return steps
    by = answer["by_name"]
    if p.stopped_at is not Step.PAY:
        steps[p.stopped_at] = (StepState.DONE, f"held: {_stopped_why(res)}")
    if answer["decision"] == "paid":
        steps[Step.APPROVE] = (StepState.DONE, f"approved by {by}")
        steps[Step.PAY] = (StepState.DONE, f"sent {money(answer['amount'], answer['currency'])}")
    else:
        word = "rejected" if answer["decision"] == "rejected" else "closed, superseded"
        steps[Step.APPROVE] = (StepState.STOPPED, f"{word} by {by}")
    return steps


def _pipeline(res: dict, p: Progress, answer=None) -> str:
    """The five steps on one card, then who acts next."""
    steps = _answered_steps(res, p, answer)
    cells = "".join(
        f"<div class='step {st}' data-step='{s}' data-state='{st}' title='{STEP_NAMES[s]}: "
        f"{STEP_MEANS[s]}'>"
        f"<span class='dot'>{ICON[st]}</span><div class='nm'>{STEP_NAMES[s]}</div>"
        f"<div "
        f"class='note'{' data-testid=step-why' if st is StepState.STOPPED else ''}>"
        f"{e(note)}</div></div>"
        for s, (st, note) in steps.items()
    )
    where = "Done" if p.stopped_at is None else f"Stopped at {STEP_NAMES[p.stopped_at]}"
    who = "No one" if answer else _who_next(res)
    nxt = "No one: nothing to do" if who == "No one" else f"<span class='who'>{e(who)}</span>"
    return (
        f"<div class='steps' data-testid='pipeline' data-stopped='{p.stopped_at or ''}' aria-label='{where}'>{cells}"
        f"<div class='nextcell'><span class='l'>Who acts next</span><span "
        f"data-testid='who-next'>{nxt}</span></div></div>"
    )


def _queue(rows: list, later: dict, answers: dict, today: date) -> str:
    """Every invoice in one table, in the same order as the cards.

    Each row shows its five steps, where it stopped and why, and who acts next."""
    head = "".join(f"<th class='c' title='{STEP_MEANS[s]}'>{STEP_NAMES[s]}</th>" for s in STEPS)
    body = []
    for r, res, p in rows:
        label, cls = _badge(r, answers)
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
        who = "No one" if r["trace_id"] in answers else _who_next(res)
        body.append(
            f"<tr class='{r['outcome']}' data-file='{e(r['file'])}' {_tags(r, res, answers)} "
            f"data-due='{_due_date(res) or ''}'><td><a "
            f"href='#{_anchor(r['file'])}'><b>{e(name)}</b><div class='f'>{e(r['file'])}</div></a></td>"
            f"<td><span class='badge {cls}'>{e(label)}</span></td><td "
            f"class='num'>{money(r['total'], r['currency'])}</td><td class='due' data-testid='due'>"
            f"{e(_due_words(res, today, r['outcome'] == 'held' and r['trace_id'] not in answers))}</td>{icons}"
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
        f"<table class='queue' data-testid='queue'><tr class='head'><th>Invoice</th><th>Decision</th><th "
        f"class='num'>Amount</th><th>Due</th>{head}<th>Stopped at, because</th><th>Who acts next</th></tr>"
        + "".join(body)
        + "</table>"
    )


FILTER_JS = """
(function(){
var o=document.getElementById('f-outcome'),t=document.getElementById('f-team'),s=document.getElementById('f-sort'),
n=document.getElementById('f-count'),body=document.querySelector('table.queue tbody');
var rows=[].slice.call(body.querySelectorAll('tr[data-file]'));rows.forEach(function(r,i){r.dataset.pos=i});
function show(el){return(!o.value||el.dataset.view===o.value)&&(!t.value||el.dataset.team===t.value)}
function go(){
rows.sort(function(a,b){
if(s.value==='due'){var x=a.dataset.due||'9999',y=b.dataset.due||'9999';if(x!==y)return x<y?-1:1}
return a.dataset.pos-b.dataset.pos}).forEach(function(r){body.appendChild(r)});
var shown=0;
document.querySelectorAll('[data-view]').forEach(function(el){var ok=show(el);el.hidden=!ok;
if(ok&&el.tagName==='TR')shown++});
document.querySelectorAll('[data-group]').forEach(function(h){
var any=document.querySelector('.inv[data-view="'+h.dataset.group+'"]:not([hidden])');h.hidden=!any});
n.textContent='Showing '+shown+' of '+rows.length+' invoices';
}
[o,t,s].forEach(function(c){c.addEventListener('change',go)});go();
})();
"""


def _filters(runs: list, by_decision: dict, answers: dict) -> str:
    """Show only one outcome or one team, and sort the table by due date. Plain script; the page works without it."""
    teams = sorted({_team(r, res, answers) for r, res in runs} - {"No one"})
    groups = "".join(
        f"<option value='{k}'>{e(DECISIONS[k][0])} ({len(by_decision[k])})</option>"
        for k in DECISIONS
        if by_decision[k]
    )
    return (
        "<form class='filters' data-testid='filters' onsubmit='return false'>"
        f"<label>Outcome<select id='f-outcome' data-testid='f-outcome'><option value=''>All</option>{groups}"
        "</select></label>"
        "<label>Team that acts next<select id='f-team' data-testid='f-team'><option value=''>All</option>"
        + "".join(f"<option>{e(t)}</option>" for t in teams)
        + "<option value='No one'>No one (nothing to do)</option></select></label>"
        "<label>Sort the table<select id='f-sort' data-testid='f-sort'><option value=''>Held first</option>"
        "<option value='due'>Due date, soonest first</option></select></label>"
        "<span id='f-count' class='count' data-testid='f-count' aria-live='polite'></span></form>"
    )


def _steps(res: dict) -> str:
    return "".join(f"<li><span class='who'>{e(s['who'])}</span>{e(s['what'])}</li>" for s in res.get("next_steps", []))


def _money_line(res: dict, answer=None) -> str:
    p = res.get("payment")
    if answer is not None and answer["decision"] == "paid":
        return (
            f"Paid {money(answer['amount'], answer['currency'])} to {e(answer['payee'])} by {_names(answer)} "
            f"after review (transfer {e(answer['transfer_id'])})"
        )
    return (
        f"Paid {money(p['amount'], p['currency'])} to {e(p['payee'])} (transfer {e(p['transfer_id'])})"
        if p
        else "Not paid"
    )


def _names(answer) -> str:
    return e(answer["by_name"]) + (f" and {e(answer['second_by'])}" if answer["second_by"] else "")


def _flash(answer) -> str:
    if answer is None:
        return ""
    what = {"paid": "Paid", "rejected": "Rejected", "superseded": "Closed"}[answer["decision"]]
    detail = f" {money(answer['amount'], answer['currency'])} to {e(answer['payee'])}" if answer["amount"] else ""
    return (
        f"<div class='flash' role='status' data-testid='flash'><b>{what}:</b> {e(answer['file'])}{detail}. "
        f"Recorded under {_names(answer)}.</div>"
    )


def _answer_rows(answer) -> str:
    when = answer["at"][:16].replace("T", " ")
    who = {"paid": "Paid by", "rejected": "Rejected by", "superseded": "Closed by"}[answer["decision"]]
    return (
        f"<dt>{who}</dt><dd data-testid='answer'>{_names(answer)}, {e(when)} UTC. {e(answer['note'])}</dd>"
        "<dt>Next step</dt><dd><ol data-testid='next'><li><span class='who'>No one</span>Nothing more to do: a person "
        "has answered this invoice.</li></ol></dd>"
    )


def _actions(r, res: dict, live: Live | None) -> str:
    """What a person can do about a held invoice: the form on the served page, how to reach it on the static one."""
    if live is None:
        return (
            "<div class='howto' data-testid='howto'>To pay or reject this invoice, open the review page: run "
            f"<span class='mono'>./review.sh</span> and go to <span class='mono'>{REVIEW_URL}</span>.</div>"
        )
    inv = res.get("invoice") or {}
    pay_ok = bool(res.get("vendor_id")) and inv.get("total") not in (None, "")
    two = second_approver_reason(RunResult.model_validate(res)) if pay_ok else None
    return (
        f"<form class='act' method='post' action='/resolve' data-testid='resolve-form' data-trace='{e(r['trace_id'])}'>"
        "<h4>Answer this invoice</h4>"
        f"<input type='hidden' name='token' value='{e(live.token)}'>"
        f"<input type='hidden' name='trace' value='{e(r['trace_id'])}'>"
        "<label>Your name<input name='by' required maxlength='80' autocomplete='name' data-testid='by'></label>"
        + (
            f"<label>Second approver's name (needed to pay: {e(two)})<input name='second' required maxlength='80' "
            "data-testid='second'></label>"
            if two
            else ""
        )
        + "<label>Why (kept in the audit trail)<textarea name='note' required maxlength='500' "
        "data-testid='note'></textarea></label><div class='btns'>"
        + (
            "<button class='btn go' type='submit' name='action' value='pay' data-testid='approve'"
            + (' onclick="this.form.second.required=true"' if two else "")
            + ">Approve and pay</button>"
            if pay_ok
            else ""
        )
        + "<button class='btn no' type='submit' name='action' value='reject' data-testid='reject'"
        + (' onclick="this.form.second.required=false"' if two else "")
        + ">Reject</button></div>"
        + (
            ""
            if pay_ok
            else "<p class='lead'>This invoice has no vendor on the approved list or no readable total, so it "
            "cannot be paid from here.</p>"
        )
        + "</form>"
    )


def _details(ledger: Ledger, r, res: dict) -> str:
    inv = res.get("invoice") or {}
    return (
        f"<details><summary>Show what was read and checked</summary><div "
        f"class='detail'>{_read(inv, res)}{_checks(res)}"
        f"<details class='full tech' data-testid='technical'><summary>Technical details</summary><div "
        f"class='detail'>{_codes(res)}{_approval(res)}{_audit(ledger, r['trace_id'])}</div></details></div></details>"
    )


def _card(
    ledger: Ledger,
    r,
    res: dict,
    p: Progress,
    later: Sequence,
    answers: dict,
    live: Live | None,
    today: date,
) -> str:
    answer = answers.get(r["trace_id"])
    waiting = r["outcome"] == "held" and not answer
    label, cls = ANSWERS[answer["decision"]] if answer else DECISIONS[r["outcome"]][:2]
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
        f"data-decision='{e(r['outcome'])}' data-answer='{e(answer['decision'] if answer else '')}' "
        f"{_tags(r, res, answers)}>"
        f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>{vendor} · "
        f"{e(number)}</h3>"
        f"<span class='amt'>{money(r['total'], r['currency'])}</span></div>{_pipeline(res, p, answer)}"
        f"<dl class='facts'><dt>Money</dt><dd data-testid='money'>{_money_line(res, answer)}</dd>"
        f"<dt>Why</dt><dd><ul data-testid='reason'>{reasons}</ul></dd>"
        f"<dt>Due</dt><dd data-testid='due'>{e(_due_words(res, today, waiting))}</dd>"
        + (f"<dt>Also found</dt><dd><ul>{''.join(f'<li>{e(x)}</li>' for x in also)}</ul></dd>" if also else "")
        + (_answer_rows(answer) if answer else f"<dt>Next step</dt><dd><ol data-testid='next'>{_steps(res)}</ol></dd>")
        + (f"<dt>Good to know</dt><dd>{e(' '.join(notes))}</dd>" if notes else "")
        + "".join(f"<dt>See also</dt><dd>{e(f)} is {kind} of this invoice and is {o}.</dd>" for f, kind, o in later)
        + f"</dl>{_actions(r, res, live) if r['outcome'] == 'held' and not answer else ''}"
        f"<div class='file'>File {e(r['file'])}</div>{_details(ledger, r, res)}</article>"
    )


def _copy_card(ledger: Ledger, r, res: dict, p: Progress, answers: dict) -> str:
    label, cls, _ = DECISIONS[r["outcome"]]
    return (
        f"<section class='inv copy {cls} {r['outcome']}' id='{_anchor(r['file'])}' data-file='{e(r['file'])}' "
        f"data-decision='{e(r['outcome'])}' {_tags(r, res, answers)}>"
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


def _codes(res: dict) -> str:
    rows = "".join(
        f"<tr><td class='mono'>{e(f['code'])}</td><td>{e(f['message'])}</td></tr>" for f in res.get("flags", [])
    )
    return f"<div><h4>Check codes</h4><table>{rows or '<tr><td>None.</td></tr>'}</table></div>"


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
        f"<p>To recheck this decision from its trail, run <span class='mono'>python main.py --replay "
        f"{e(trace_id)}</span></p>"
        f"<table><tr><th>Time (UTC)</th><th>Step</th><th>By</th><th>Result</th></tr>{rows}</table></div>"
    )


def _page(title: str, body: str, token: str | None = None) -> bytes:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
        f"content='width=device-width,initial-scale=1'><title>{e(title)}</title><style>{CSS}</style></head><body>"
        f"<main><div class='confirm' data-testid='message'>{body}</div></main></body></html>"
    ).encode()


def _confirm_body(token: str, trace: str, by: str, second: str | None, note: str, pre: Preview) -> str:
    hidden = "".join(
        f"<input type='hidden' name='{k}' value='{e(v)}'>"
        for k, v in (("token", token), ("trace", trace), ("note", note), ("action", "pay"))
    )
    problems = "".join(f"<li>{e(x)}</li>" for x in pre.reasons)
    second_field = (
        "<label>Second approver<input name='second' required maxlength='80' data-testid='confirm-second' "
        f"value='{e(second or '')}'></label>"
        if pre.second_needed or second
        else ""
    )
    return (
        "<h1>Pay this invoice?</h1>"
        "<h2>It was held because</h2>"
        f"<ul data-testid='confirm-problems'>{problems}</ul>"
        f"<p class='big' data-testid='confirm-amount'>{e(pre.amount)}</p>"
        f"<p>to <b data-testid='confirm-payee'>{e(pre.payee)}</b>, for {e(pre.file)}.</p>"
        f"<p>Why you are paying it: {e(note)}</p><p>The money is sent once. A second click cannot send it "
        "again.</p><form class='act' method='post' action='/resolve'>"
        f"{hidden}<input type='hidden' name='confirmed' value='1'>"
        f"<label>Your name<input name='by' required maxlength='80' data-testid='confirm-by' value='{e(by)}'></label>"
        f"{second_field}<div class='btns'>"
        "<button class='btn go' type='submit' data-testid='confirm-pay'>Yes, pay it</button>"
        "<a class='btn plain' href='/' data-testid='cancel' style='text-decoration:none'>No, go back</a></div></form>"
    )


def make_handler(state: Path, token: str, port: int) -> type[BaseHTTPRequestHandler]:
    """The review page's request handler. It reads and writes the ledger at `state`; every form carries `token`."""
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "InvoiceReview"

        def log_message(self, format: str, *args) -> None:
            pass

        def _send(self, code: int, body: bytes, extra: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _local(self) -> bool:
            """Only this machine's own page may ask: a page on another site could send the same form."""
            if self.headers.get("Host") not in hosts:
                return False
            origin = self.headers.get("Origin")
            return origin is None or urlsplit(origin).netloc in hosts

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path != "/" or not self._local():
                return self._send(404, _page("Not found", "<h1>Not found</h1><p><a href='/'>Review page</a></p>"))
            ledger = Ledger(state)
            try:
                flash = parse_qs(url.query).get("done", [None])[0]
                self._send(200, render(ledger, None, live=Live(token, flash)).encode())
            finally:
                ledger.conn.close()

        def do_POST(self) -> None:
            if urlsplit(self.path).path != "/resolve" or not self._local():
                return self._send(
                    403, _page("Refused", "<h1>Refused</h1><p>This request did not come from the page.</p>")
                )
            size = min(int(self.headers.get("Content-Length") or 0), 20_000)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode("utf-8", "replace")).items()}
            if not secrets.compare_digest(form.get("token", ""), token):
                return self._send(403, _page("Refused", "<h1>Refused</h1><p>Open the page again and retry.</p>"))
            ledger = Ledger(state)
            try:
                code, body, extra = self._answer(ledger, form)
            finally:
                ledger.conn.close()
            self._send(code, body, extra)

        def _answer(self, ledger: Ledger, form: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
            trace, by, note = form.get("trace", ""), form.get("by", ""), form.get("note", "")
            back = "<p><a href='/'>Back to the review page</a></p>"
            try:
                action = Action(form.get("action", ""))
                if action is Action.PAY and form.get("confirmed") != "1":
                    second = form.get("second", "")
                    pre = payment_preview(ledger, trace, by, second)
                    body = _confirm_body(token, trace, clean("who you are", by), second, clean("why", note), pre)
                    return 200, _page("Confirm", body), {}
                done = resolve(ledger, trace, action, by, note, form.get("second"))
            except AlreadyResolved as err:
                return 200, _page("Already answered", f"<h1>Already answered</h1><p>{e(str(err))}</p>{back}"), {}
            except ValueError:
                return 400, _page("Refused", f"<h1>Choose pay or reject</h1>{back}"), {}
            except (ResolveRefused, LedgerBusy) as err:
                return 409, _page("Not done", f"<h1>Not done</h1><p data-testid='refused'>{e(str(err))}</p>{back}"), {}
            return 303, b"", {"Location": f"/?done={quote(done.trace_id)}#{_anchor(done.file)}"}

    return Handler


def serve(state: Path, port: int = DEFAULT_PORT, open_browser: bool = True) -> ThreadingHTTPServer:
    """Start the review page on 127.0.0.1 (not reachable from other machines). Returns the running server."""
    token = secrets.token_urlsafe(24)
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(state, token, port))
    if port == 0:  # an ephemeral port is only known once bound
        server.RequestHandlerClass = make_handler(state, token, server.server_address[1])
    if open_browser:
        threading.Timer(0.5, webbrowser.open, (f"http://127.0.0.1:{server.server_address[1]}/",)).start()
    return server


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state", type=Path, default=ROOT / "var" / "ap_state.db")
    ap.add_argument(
        "--batch", type=Path, help="show only the decisions listed in this file (main.py writes var/last_batch.json)"
    )
    ap.add_argument("--export", type=Path, default=ROOT / "var" / "dashboard.html", help="where to write the page")
    ap.add_argument("--serve", action="store_true", help="serve the page on 127.0.0.1 with buttons for held invoices")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-open", action="store_true", help="with --serve: do not open a browser")
    args = ap.parse_args()
    if not args.state.exists():
        raise SystemExit(f"{args.state} not found. Run: python main.py --invoice_path=data/invoices")
    if args.serve:
        server = serve(args.state, args.port, open_browser=not (args.no_open or os.environ.get("NO_OPEN")))
        print(f"Review page: http://127.0.0.1:{server.server_address[1]}/  (Ctrl-C to stop)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Stopped.")
        return
    args.export.parent.mkdir(parents=True, exist_ok=True)
    log = args.export.parent / "run.log"
    batch = json.loads(args.batch.read_text()) if args.batch else None
    args.export.write_text(render(Ledger(args.state), log.name if log.exists() else None, batch))
    print(f"Wrote {args.export}")


if __name__ == "__main__":
    main()
