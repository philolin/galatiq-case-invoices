"""A person answers a held invoice: pay once, reject, refuse what cannot be answered, close the other half of a pair."""

import json

import pytest
from conftest import INVOICES

from invoice_agents.domain import Outcome
from invoice_agents.resolve import Action, AlreadyResolved, ResolveRefused, resolve
from invoice_agents.store import Reference
from main import main

BATCH = sorted(INVOICES.iterdir())


def transfers(ledger) -> int:
    return ledger.conn.execute("SELECT COUNT(*) FROM bank_transfers").fetchone()[0]


@pytest.fixture
def batch(pipeline):
    return {r.file: r for r in pipeline.run_batch(BATCH)}


def test_paying_a_held_invoice_pays_once_and_records_who_and_why(batch, ledger):
    before = transfers(ledger)
    done = resolve(ledger, "invoice_1005.json", Action.PAY, "Dana Lee", "Purchasing confirmed the stock")
    assert done.decision == "paid" and done.amount == "15225.00" and done.payee == "Global Supply Chain Partners"
    assert transfers(ledger) == before + 1
    row = ledger.resolution(batch["invoice_1005.json"].trace_id)
    assert (row["by_name"], row["note"], row["transfer_id"]) == (
        "Dana Lee",
        "Purchasing confirmed the stock",
        done.transfer_id,
    )
    event = [e for e in ledger.audit_trail(done.trace_id) if e["stage"] == "resolve"][0]
    assert event["actor"] == "person:Dana Lee" and json.loads(event["evidence_json"])["note"].startswith("Purchasing")
    assert all(q["file"] != "invoice_1005.json" for q in ledger.review_queue())


def test_a_second_click_or_a_rerun_never_pays_again(batch, ledger, pipeline):
    resolve(ledger, "invoice_1005.json", Action.PAY, "Dana", "ok")
    sent = transfers(ledger)
    with pytest.raises(AlreadyResolved) as again:
        resolve(ledger, batch["invoice_1005.json"].trace_id, Action.PAY, "Eve", "me too")
    assert again.value.decision == "paid" and "Dana" in str(again.value)
    runs = len(ledger.runs())
    rerun = {r.file: r for r in pipeline.run_batch(BATCH)}
    assert all(r.decided_earlier for r in rerun.values())
    assert (transfers(ledger), len(ledger.runs())) == (sent, runs)
    assert ledger.resolution(batch["invoice_1005.json"].trace_id)["by_name"] == "Dana"
    assert [q["file"] for q in ledger.review_queue()].count("invoice_1005.json") == 0


def test_a_crash_after_the_bank_moved_money_is_finished_without_a_second_transfer(batch, ledger, monkeypatch):
    def die(*a, **k):
        raise RuntimeError("killed before the answer was recorded")

    real = ledger.record_resolution
    monkeypatch.setattr(ledger, "record_resolution", die)
    with pytest.raises(RuntimeError):
        resolve(ledger, "invoice_1005.json", Action.PAY, "Dana", "ok")
    assert ledger.resolution(batch["invoice_1005.json"].trace_id) is None
    monkeypatch.setattr(ledger, "record_resolution", real)
    sent = transfers(ledger)
    done = resolve(ledger, "invoice_1005.json", Action.PAY, "Dana", "ok")
    assert transfers(ledger) == sent and done.transfer_id


def test_reject_closes_the_hold_and_pays_nothing(batch, ledger):
    before = transfers(ledger)
    done = resolve(ledger, "invoice_1002.txt", Action.REJECT, "Dana", "Vendor shipped 15 too many")
    assert done.decision == "rejected" and transfers(ledger) == before
    assert ledger.resolution(done.trace_id)["decision"] == "rejected"
    with pytest.raises(AlreadyResolved):
        resolve(ledger, "invoice_1002.txt", Action.PAY, "Dana", "changed my mind")
    assert transfers(ledger) == before


@pytest.mark.parametrize(
    ("ref", "why"),
    [
        ("invoice_1015.csv", "paid"),  # paid by the pipeline
        ("invoice_1003.txt", "rejected"),  # rejected by the pipeline
        ("invoice_9999.json", "No invoice"),
    ],
)
def test_only_a_held_invoice_can_be_resolved(batch, ledger, ref, why):
    before = transfers(ledger)
    with pytest.raises(ResolveRefused, match=why):
        resolve(ledger, ref, Action.PAY, "Dana", "x")
    assert transfers(ledger) == before and ledger.resolutions() == []


@pytest.mark.parametrize(("by", "note"), [("", "why"), ("  ", "why"), ("Dana", ""), (None, None), ("Dana", "x" * 600)])
def test_a_name_and_a_reason_are_required(batch, ledger, by, note):
    with pytest.raises(ResolveRefused):
        resolve(ledger, "invoice_1005.json", Action.PAY, by, note)
    assert ledger.resolutions() == [] and transfers(ledger) == 4


def test_paying_one_of_a_pair_closes_the_other_unpaid(batch, ledger):
    assert (
        batch["invoice_1004.json"].outcome is Outcome.HELD
        and batch["invoice_1004_revised.json"].outcome is Outcome.HELD
    )
    before = transfers(ledger)
    done = resolve(ledger, "invoice_1004_revised.json", Action.PAY, "Dana", "the revision stands")
    assert done.superseded == ("invoice_1004.json",) and transfers(ledger) == before + 1
    other = ledger.resolution(batch["invoice_1004.json"].trace_id)
    assert (
        other["decision"] == "superseded" and other["related_trace"] == done.trace_id and other["transfer_id"] is None
    )
    assert not {"invoice_1004.json", "invoice_1004_revised.json"} & {q["file"] for q in ledger.review_queue()}
    with pytest.raises(AlreadyResolved):
        resolve(ledger, "invoice_1004.json", Action.PAY, "Eve", "pay the old one too")
    assert transfers(ledger) == before + 1


def test_paying_the_original_closes_the_revision_unpaid(batch, ledger):
    done = resolve(ledger, "invoice_1004.json", Action.PAY, "Dana", "the original stands")
    assert done.amount == "1890.00" and done.superseded == ("invoice_1004_revised.json",)
    assert ledger.resolution(batch["invoice_1004_revised.json"].trace_id)["decision"] == "superseded"


def test_an_obligation_already_paid_under_that_vendor_and_number_is_reported_not_paid(pipeline, ledger):
    pipeline.run(INVOICES / "invoice_1004.json")  # paid on its own, as when the revision arrives later
    revised = pipeline.run(INVOICES / "invoice_1004_revised.json")
    assert revised.outcome is Outcome.HELD
    with pytest.raises(ResolveRefused, match="already paid"):
        resolve(ledger, "invoice_1004_revised.json", Action.PAY, "Dana", "pay the difference")
    assert transfers(ledger) == 1 and ledger.resolution(revised.trace_id) is None
    resolve(ledger, "invoice_1004_revised.json", Action.REJECT, "Dana", "repeat")  # she can still turn it down


def test_an_invoice_with_no_approved_vendor_cannot_be_paid_from_here(pipeline, ledger, tmp_path):
    stranger = tmp_path / "stranger.json"
    stranger.write_text(
        json.dumps(
            {
                "invoice_number": "S-1",
                "vendor": {"name": "Nobody Ltd."},
                "date": "2026-03-02",
                "due_date": "2026-04-01",
                "payment_terms": "Net 30",
                "currency": "USD",
                "line_items": [{"item": "WidgetA", "quantity": 2, "unit_price": 250.0}],
                "subtotal": 500.0,
                "tax_amount": 0.0,
                "total": 500.0,
            }
        )
    )
    assert pipeline.run(stranger).outcome is Outcome.HELD
    with pytest.raises(ResolveRefused, match="cannot be paid from here"):
        resolve(ledger, "stranger.json", Action.PAY, "Dana", "pay it")
    assert transfers(ledger) == 0


def test_the_command_line_answers_a_hold_and_lists_it(tmp_path, inventory, capsys):
    state = ["--state", str(tmp_path / "s.db"), "--inventory", str(inventory)]
    assert main([*state, "--invoice_path", str(INVOICES), "--summary-only"]) == 0
    answer = ["--resolve", "invoice_1005.json", "--by", "Dana", "--note", "stock confirmed"]
    assert main([*state, *answer, "--pay"]) == 0
    assert main([*state, *answer, "--pay"]) == 0  # the same answer again changes nothing
    assert main([*state, *answer, "--reject"]) == 1  # a different answer is refused
    assert main([*state, "--resolve", "invoice_1005.json", "--pay", "--by", "Dana"]) == 1  # no note
    assert main([*state, "--queue"]) == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "Answered by a person" in text and "paid by Dana" in text and "stock confirmed" in text
    assert Reference(inventory).item("WidgetA")


def test_the_card_steps_show_what_the_person_did(batch, ledger):
    import re

    import dashboard

    resolve(ledger, "invoice_1005.json", Action.PAY, "Dana Lee", "Purchasing confirmed the stock")
    resolve(ledger, "invoice_1010.txt", Action.REJECT, "Sam Roe", "price not agreed")
    page = dashboard.render(ledger)

    def states(file: str) -> dict[str, str]:
        card = next(a for a in page.split("<article")[1:] if f"data-file='{file}'" in a.split(">", 1)[0])
        return dict(re.findall(r"data-step='(\w+)' data-state='(\w+)'", card))

    assert states("invoice_1005.json") == dict.fromkeys(["read", "extract", "validate", "approve", "pay"], "done")
    rejected = states("invoice_1010.txt")
    assert (rejected["approve"], rejected["pay"]) == ("stopped", "not_reached")
    assert "approved by Dana Lee" in page and "rejected by Sam Roe" in page
