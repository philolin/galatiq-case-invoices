"""Two people pay a large or security-held invoice; one person is enough for the rest and for a rejection."""

import json
import threading

import pytest
from conftest import INVOICES
from test_resolve import transfers
from test_review_server import call, token_of

import dashboard
from invoice_agents.domain import Outcome
from invoice_agents.resolve import Action, ResolveRefused, resolve
from main import main

BATCH = sorted(INVOICES.iterdir())


@pytest.fixture
def big(pipeline, big_invoice):
    result = pipeline.run(big_invoice)
    assert result.outcome is Outcome.HELD and result.invoice.total > 25000
    return result


def test_one_name_cannot_pay_an_invoice_over_25000(big, ledger):
    with pytest.raises(ResolveRefused, match="needs a second person"):
        resolve(ledger, big.file, Action.PAY, "intern", "looks fine")
    assert transfers(ledger) == 0 and ledger.resolution(big.trace_id) is None


@pytest.mark.parametrize("second", ["INTERN", "  in tern ", "intern", "Intern.", "intern!", "'Intern'"])
def test_the_same_name_twice_is_refused_ignoring_case_spaces_and_punctuation(big, ledger, second):
    with pytest.raises(ResolveRefused, match="different person"):
        resolve(ledger, big.file, Action.PAY, "Intern", "ok", second)
    assert transfers(ledger) == 0


def test_two_different_people_pay_it_and_both_are_in_the_audit_trail(big, ledger):
    done = resolve(ledger, big.file, Action.PAY, "Dana Lee", "price confirmed with vendor", "Sam Cho")
    assert transfers(ledger) == 1 and "Dana Lee and Sam Cho" in done.summary()
    assert ledger.resolution(big.trace_id)["second_by"] == "Sam Cho"
    event = [e for e in ledger.audit_trail(big.trace_id) if e["stage"] == "resolve"][0]
    assert json.loads(event["evidence_json"])["second_by"] == "Sam Cho"


def test_rejecting_needs_one_person(big, ledger):
    done = resolve(ledger, big.file, Action.REJECT, "Dana", "wrong price")
    assert done.decision == "rejected" and transfers(ledger) == 0


def test_a_security_hold_needs_two_people_at_any_amount(pipeline, ledger):
    results = {r.file: r for r in pipeline.run_batch(BATCH)}
    lookalike = results["invoice_1012.pdf"]
    assert lookalike.invoice.total < 25000
    with pytest.raises(ResolveRefused, match="security reason"):
        resolve(ledger, lookalike.file, Action.PAY, "Dana", "ok")
    before = transfers(ledger)
    resolve(ledger, lookalike.file, Action.PAY, "Dana", "ok", "Sam")
    assert transfers(ledger) == before + 1


def test_a_small_ordinary_hold_still_needs_one_person(pipeline, ledger):
    pipeline.run_batch(BATCH)
    done = resolve(ledger, "invoice_1005.json", Action.PAY, "Dana", "stock confirmed")
    assert done.decision == "paid" and ledger.resolution(done.trace_id)["second_by"] is None


def test_the_command_line_takes_a_second_name(big, ledger, inventory, capsys):
    state = ["--state", str(ledger.path), "--inventory", str(inventory)]
    base = ["--resolve", big.file, "--pay", "--note", "price confirmed"]
    assert main([*state, *base, "--by", "intern"]) == 1
    assert main([*state, *base, "--by", "intern", "--second", "Intern"]) == 1
    assert main([*state, *base, "--by", "Dana", "--second", "Sam"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "needs a second person" in out and "different person" in out and "approved by Dana and Sam" in out
    assert main([*state, "--queue"]) == 0
    assert "paid by Dana and Sam" in " ".join(capsys.readouterr().out.split())


@pytest.fixture
def served(big, ledger):
    server = dashboard.serve(ledger.path, 0, open_browser=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_the_page_asks_for_a_second_name_only_where_it_is_needed(pipeline, big, ledger, served):
    pipeline.run_batch(BATCH)
    _, html, _ = call(served + "/")
    cards = [c for c in html.split("<article ")[1:]]
    mine = next(c for c in cards if "invoice_big.txt" in c)
    plain = next(c for c in cards if "invoice_1005.json" in c)
    assert "name='second' required" in mine and "name='second'" not in plain


def test_the_page_refuses_one_name_and_shows_both_on_the_confirmation_and_the_card(big, ledger, served):
    _, html, _ = call(served + "/")
    form = {"token": token_of(html), "trace": big.trace_id, "action": "pay", "by": "intern", "note": "ok"}
    code, body, _ = call(served + "/resolve", form)
    assert code == 409 and "needs a second person" in body
    code, body, _ = call(served + "/resolve", {**form, "second": " INTERN "})
    assert code == 409 and "different person" in body
    code, body, _ = call(served + "/resolve", {**form, "second": "Sam"})
    assert code == 200 and "value='intern'" in body and "value='Sam'" in body and transfers(ledger) == 0
    code, _, headers = call(served + "/resolve", {**form, "second": "Sam", "confirmed": "1"})
    assert code == 303 and transfers(ledger) == 1
    _, after, _ = call(served + headers["Location"])
    assert "intern and Sam" in after


def test_the_confirmation_lists_the_problems_before_the_amount_and_payee(big, ledger, served):
    _, html, _ = call(served + "/")
    form = {
        "token": token_of(html),
        "trace": big.trace_id,
        "action": "pay",
        "by": "Dana",
        "note": "ok",
        "second": "Sam",
    }
    _, body, _ = call(served + "/resolve", form)
    problem = "WidgetA is billed at $3,000.00 a unit, 1100% above our catalog price of $250.00."
    assert problem in body and body.index("confirm-problems") < body.index("confirm-amount")
    assert body.index(problem) < body.index("$30,000.00") < body.index("Consolidated Materials Group")
