"""Write the results dashboard: one static HTML page that shows every invoice's decision, the reason,
and what a person does next. It reads the ledger only, needs no server, and loads nothing from the internet.

  python dashboard.py                      write var/dashboard.html, a read-only copy
  python dashboard.py --export out.html    write it somewhere else
  python dashboard.py --serve              the same page on 127.0.0.1, where a person pays or rejects held invoices
                                           (./run.sh ends by starting this)
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import secrets
import sqlite3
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

from invoice_agents.agents import Suggestion
from invoice_agents.domain import SEVERITY, Flag, FlagCode, Outcome, Severity, deciding, read_field_by_field
from invoice_agents.domain import money as _money
from invoice_agents.orchestrator import RunResult
from invoice_agents.progress import STEPS, Progress, Step, StepState, progress
from invoice_agents.render import SHORT, suggestion_words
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
SEVERITY_WORDS = {Severity.BLOCK: "Stops payment", Severity.REVIEW: "Needs a person", Severity.INFO: "Note"}

# Display order is the order of urgency: what needs a person first.
DECISIONS = {
    "held": (
        "Held for review",
        "warn",
        "Nothing was paid, and the system never pays a held invoice by itself. Each card says which team acts next. "
        "When that is done, a person answers it on this page: pay it, or reject it.",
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

TEMPLATES = ROOT / "templates"
CSS = (TEMPLATES / "results.css").read_text(encoding="utf-8")
PAGE_JS = (TEMPLATES / "results.js").read_text(encoding="utf-8")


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


def _visible_runs(ledger: Ledger, batch: list[str] | None) -> list[tuple]:
    rows = ledger.runs()
    # a retryable hold that a later run of the same file decided again is history, not a decision
    retried = {
        r["trace_id"]
        for i, r in enumerate(rows)
        if r["retryable"] and any(x["file"] == r["file"] and x["outcome"] for x in rows[i + 1 :])
    }
    return [
        (r, json.loads(r["result_json"]) if r["result_json"] else {})
        for r in rows
        if r["outcome"] and r["trace_id"] not in retried and (batch is None or r["trace_id"] in batch)
    ]


def _later_files(runs: list, answers: dict) -> dict[str, list]:
    """earlier file -> later files that revise or may repeat it"""
    files = {r["file"] for r, _ in runs}
    later: dict[str, list] = defaultdict(list)
    for r, res in runs:
        for f in res.get("flags", []):
            kind = {
                FlagCode.REVISED_INVOICE: "a revision",
                FlagCode.POSSIBLE_DUPLICATE: "a possible repeat",
                FlagCode.DUPLICATE_INVOICE: "a duplicate copy",
            }.get(f["code"])
            if kind and f["evidence"].get("prior_file") in files:
                later[f["evidence"]["prior_file"]].append((r["file"], kind, _badge(r, answers)[0].lower()))
    return later


def _tile_notes(runs: list, answers: dict, n_copies: int) -> dict[str, str]:
    paid_by_ccy: dict[str, Decimal] = defaultdict(Decimal)
    for r, res in runs:
        if r["outcome"] == "paid":
            paid_by_ccy[res["payment"]["currency"]] += Decimal(res["payment"]["amount"])
    paid_total = ", ".join(money(v, k) for k, v in paid_by_ccy.items()) or "$0.00"
    by_hand = [a for r, _ in runs if (a := answers.get(r["trace_id"])) and a["decision"] == "paid"]
    hand_ccy: dict[str, Decimal] = defaultdict(Decimal)
    for a in by_hand:
        hand_ccy[a["currency"]] += Decimal(a["amount"])
    return {
        "held": "a team must act before anything is paid",
        "answered": ", ".join(money(v, k) + " paid" for k, v in hand_ccy.items()) or "nothing was paid",
        "rejected": "not paid" + (f"; {n_copies} are duplicate copies" if n_copies else ""),
        "paid": f"{paid_total} sent",
    }


def _intro(runs: list, n_copies: int) -> str:
    if not runs:
        return "Nothing has been checked yet."
    when = datetime.fromisoformat(runs[-1][0]["finished_at"]).astimezone().strftime("%B %-d, %Y at %-I:%M %p")
    return f"{len(runs)} invoice files checked on {when}." + (
        f" {n_copies} of them are duplicate copies of another file and were not paid again." if n_copies else ""
    )


def _tiles(count: dict[str, int], sub: dict[str, str]) -> list[str]:
    out = ["<div class='tiles'>"]
    for key, (label, cls, _) in DECISIONS.items():
        if key == "answered" and not count[key]:
            continue
        out.append(
            f"<a class='tile {cls}' href='#{key}' data-testid='tile-{key}'><div class='n'>{count[key]}</div>"
            f"<div class='l'>{e(label)}</div><div class='s'>{e(sub[key])}</div></a>"
        )
    out.append("</div>")
    return out


def _groups(
    ledger: Ledger,
    by_decision: dict[str, list],
    steps: dict,
    later: dict[str, list],
    answers: dict,
    originals: dict,
    live: Live | None,
    today: date,
) -> list[str]:
    out: list[str] = []
    for key, (label, _cls, meaning) in DECISIONS.items():
        items = by_decision[key]
        if key == "answered" and not items:
            continue
        out.append(
            f"<h2 id='{key}' data-group='{key}'>{e(label)} <small>({len(items)})</small></h2>"
            f"<p class='lead' data-group='{key}'>{e(meaning)}</p>"
        )
        if not items:
            out.append("<p>None.</p>")
        for r, res in items:
            p, doc = steps[r["trace_id"]], _original_pane(originals[r["trace_id"]])
            out.append(
                _copy_card(ledger, r, res, p, answers, doc)
                if _copy_of(res)
                else _card(ledger, r, res, p, later.get(r["file"], []), answers, doc, live, today)
            )
    return out


def _footer(run_log: str | None, has_runs: bool) -> str:
    source = (
        f"<a href='{e(run_log)}'>the output of the run that made it</a>"
        if run_log
        else "the output of <span class='mono'>./run.sh</span>"
    )
    return (
        f"<footer><b>For the people who run this system.</b> The page shows the decisions recorded in <span "
        f"class='mono'>var/ap_state.db</span>; see {source}. "
        "Each card's Technical details hold the codes, the audit trail and how to recheck the decision."
        f"</footer></main>{f'<script>{PAGE_JS}</script>' if has_runs else ''}</body></html>"
    )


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
    runs = _visible_runs(ledger, batch)
    steps = {
        r["trace_id"]: progress(
            RunResult.model_validate(res), [ev["stage"] for ev in ledger.audit_trail(r["trace_id"])]
        )
        for r, res in runs
    }
    by_decision: dict[str, list] = defaultdict(list)
    for r, res in runs:
        by_decision[_view(r, answers)].append((r, res))
    later = _later_files(runs, answers)
    originals = {r["trace_id"]: _original(ledger, r) for r, _ in runs}
    count = {k: len(by_decision[k]) for k in DECISIONS}
    n_copies = sum(_copy_of(res) is not None for _, res in runs)
    flash = _flash(answers.get(live.flash)) if live and live.flash else ""
    out = [
        f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'>"
        f"<title>Invoice results</title><style>{CSS}</style></head><body>",
        f"<header><h1>Invoice results</h1><p>{e(_intro(runs, n_copies))} Each card says what was decided, why, and "
        "what happens next.</p></header><main>",
        flash,
        *_tiles(count, _tile_notes(runs, answers, n_copies)),
    ]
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
        out.append(READER)
        out += _groups(ledger, by_decision, steps, later, answers, originals, live, today)
    else:
        out.append(
            "<p data-testid='empty'>No invoice files were found, so nothing was checked and nothing was paid. "
            "Put invoice files (PDF, text, JSON, CSV or XML) in the folder and run it again.</p>"
        )
    out.append(_footer(run_log, bool(runs)))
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
    flags = [Flag(code=FlagCode(f["code"]), message="") for f in res.get("flags", [])]
    decided = deciding(flags, read_field_by_field(res["file"], res.get("kind")), Outcome(res["outcome"]))
    short = list(dict.fromkeys(SHORT[f.code] for f in decided))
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
        f"<div class='flash' role='status' data-testid='flash'><b>{what}:</b> {e(answer['file'])}{detail.rstrip('.')}. "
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
            "<div class='howto' data-testid='howto'>This copy of the page is read-only. To pay or reject this "
            "invoice, run <span class='mono'>./run.sh</span>: the page it opens has Approve and Reject buttons.</div>"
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
    doc: str,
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
        f"{_tags(r, res, answers)}><div class='decision'>"
        f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>{vendor} · "
        f"{e(number)}</h3>"
        f"<span class='amt'>{money(r['total'], r['currency'])}</span></div>{_pipeline(res, p, answer)}"
        f"<dl class='facts'><dt>Money</dt><dd data-testid='money'>{_money_line(res, answer)}</dd>"
        f"<dt>Why</dt><dd><ul data-testid='reason'>{reasons}</ul></dd>"
        f"<dt>Due</dt><dd data-testid='due'>{e(_due_words(res, today, waiting))}</dd>"
        + (f"<dt>Also found</dt><dd><ul>{''.join(f'<li>{e(x)}</li>' for x in also)}</ul></dd>" if also else "")
        + (_answer_rows(answer) if answer else f"<dt>Next step</dt><dd><ol data-testid='next'>{_steps(res)}</ol></dd>")
        + (_suggestion(res) if waiting else "")
        + (f"<dt>Good to know</dt><dd>{e(' '.join(notes))}</dd>" if notes else "")
        + "".join(f"<dt>See also</dt><dd>{e(f)} is {kind} of this invoice and is {o}.</dd>" for f, kind, o in later)
        + f"</dl>{_actions(r, res, live) if r['outcome'] == 'held' and not answer else ''}"
        f"<div class='file'>File {e(r['file'])}</div>{_details(ledger, r, res)}</div>{doc}</article>"
    )


READER = (
    "<nav class='reader' id='reader' data-testid='reader' hidden><a class='btn plain' href='#queue' "
    "data-testid='reader-back'>← All invoices</a><span class='pos' data-testid='reader-pos'></span>"
    "<span class='keys'>← → to move, Esc to go back</span><button type='button' class='btn plain' "
    "data-testid='reader-prev' data-go='-1'>‹ Previous</button><button type='button' class='btn' "
    "data-testid='reader-next' data-go='1'>Next ›</button></nav>"
)


def _original(ledger: Ledger, r) -> sqlite3.Row | None:
    """The file this run decided, exactly as received, found by the hash the read step recorded."""
    ingest = next((ev for ev in ledger.audit_trail(r["trace_id"]) if ev["stage"] == "ingest"), None)
    sha = json.loads(ingest["evidence_json"]).get("sha256") if ingest else r["sha256"]
    return ledger.document(sha) if sha else None


def _original_pane(doc: sqlite3.Row | None) -> str:
    """The invoice beside its decision. A PDF is shown by the browser's own viewer; any other file as plain text,
    never as a page, so markup in an invoice cannot run here."""
    if doc is None:
        return (
            "<aside class='doc' data-testid='original'><h4>The invoice as received</h4>"
            "<p>This ledger did not keep the original file.</p></aside>"
        )
    data, pdf = bytes(doc["bytes"]), doc["name"].lower().endswith(".pdf")
    body = (
        f"<iframe class='pdf' title='{e(doc['name'])}'></iframe>"
        if pdf
        else f"<pre>{html.escape(data.decode('utf-8', 'replace'))}</pre>"
    )
    return (
        f"<aside class='doc' data-testid='original' data-type='{'application/pdf' if pdf else 'text/plain'}' "
        f"data-b64='{base64.b64encode(data).decode()}'><div class='dochead'><h4>The invoice as received</h4>"
        f"<span class='f'>{e(doc['name'])}</span><a href='#' class='open' data-testid='open-original'>Open in a "
        f"new tab</a></div>{body}</aside>"
    )


def _suggestion(res: dict) -> str:
    if not res.get("suggestion"):
        return ""
    words = suggestion_words(Suggestion.model_validate(res["suggestion"]))
    return f"<dt>AI suggestion</dt><dd data-testid='suggestion'>{e(words)}</dd>"


def _copy_card(ledger: Ledger, r, res: dict, p: Progress, answers: dict, doc: str) -> str:
    label, cls, _ = DECISIONS[r["outcome"]]
    return (
        f"<section class='inv copy {cls} {r['outcome']}' id='{_anchor(r['file'])}' data-file='{e(r['file'])}' "
        f"data-decision='{e(r['outcome'])}' {_tags(r, res, answers)}><div class='decision'>"
        f"<div class='top'><span class='badge {cls}' data-testid='decision'>{e(label)}</span><h3>Duplicate copy of "
        f"{e(_copy_of(res))}</h3></div>{_pipeline(res, p)}"
        f"<dl class='facts'><dt>Money</dt><dd data-testid='money'>{_money_line(res)}</dd>"
        f"<dt>Why</dt><dd><ul "
        f"data-testid='reason'>{''.join(f'<li>{e(x)}</li>' for x in res.get('reasons', []))}</ul></dd>"
        f"<dt>Next step</dt><dd><ol data-testid='next'>{_steps(res)}</ol></dd></dl><div class='file'>File "
        f"{e(r['file'])}</div>{_details(ledger, r, res)}</div>{doc}</section>"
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
            back = "<p><a href='/'>Back to the results page</a></p>"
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
    """Serve the results page, with Approve and Reject on held invoices, on 127.0.0.1 (not reachable from other
    machines). Returns the running server."""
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
        browse = not (args.no_open or os.environ.get("NO_OPEN"))
        try:
            server = serve(args.state, args.port, browse)
        except OSError:  # the port is taken, often by this page from an earlier run: use any free one
            server = serve(args.state, 0, browse)
        print(
            f"Results page: http://127.0.0.1:{server.server_address[1]}/\n"
            "Approve and pay, or reject, each held invoice there. Press Ctrl-C here when you are done.",
            flush=True,
        )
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
