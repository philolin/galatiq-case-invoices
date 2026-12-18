"""The review page over real HTTP: the confirmation, one payment across double clicks, and the guards on POST."""

import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest
from conftest import INVOICES

import dashboard
from invoice_agents.store import Ledger

BATCH = sorted(INVOICES.iterdir())


@pytest.fixture
def page(pipeline, ledger):
    pipeline.run_batch(BATCH)
    server = dashboard.serve(ledger.path, 0, open_browser=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield base, server
    server.shutdown()
    server.server_close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def call(url, data=None, headers=None):
    req = urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode() if data else None, headers=headers or {}
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(req) as r:
            return r.status, r.read().decode(), r.headers
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode(), err.headers


def token_of(html: str) -> str:
    return html.split("name='token' value='")[1].split("'")[0]


def trace_of(ledger, file: str) -> str:
    return ledger.run_to_resolve(file)["trace_id"]


def transfers(ledger) -> int:
    return ledger.conn.execute("SELECT COUNT(*) FROM bank_transfers").fetchone()[0]


def test_held_cards_have_the_form_and_nothing_else_does(page):
    _, html, _ = call(page[0] + "/")
    assert html.count("data-testid='resolve-form'") == 10
    assert "Approve and pay" in html and "name='by' required" in html and "name='note' required" in html


def test_paying_asks_first_then_pays_once_even_if_the_button_is_pressed_twice(page, ledger):
    base, _ = page
    _, html, _ = call(base + "/")
    form = {
        "token": token_of(html),
        "trace": trace_of(ledger, "invoice_1005.json"),
        "action": "pay",
        "by": "Dana",
        "note": "ok",
    }
    before = transfers(ledger)
    code, confirm, _ = call(base + "/resolve", form)
    assert code == 200 and "$15,225.00" in confirm and "Global Supply Chain Partners" in confirm
    assert transfers(ledger) == before  # asking is not paying
    first = call(base + "/resolve", {**form, "confirmed": "1"})
    second = call(base + "/resolve", {**form, "confirmed": "1"})
    assert first[0] == 303 and second[0] == 200 and "already" in second[1].lower()
    assert transfers(ledger) == before + 1
    _, after, _ = call(base + first[2]["Location"])
    assert "Paid after review" in after and "Dana" in after


def test_reject_records_the_answer_and_pays_nothing(page, ledger):
    base, _ = page
    _, html, _ = call(base + "/")
    before = transfers(ledger)
    code, _, _ = call(
        base + "/resolve",
        {
            "token": token_of(html),
            "trace": trace_of(ledger, "invoice_1002.txt"),
            "action": "reject",
            "by": "Dana",
            "note": "no",
        },
    )
    assert code == 303 and transfers(ledger) == before
    assert Ledger(ledger.path).resolution(trace_of(ledger, "invoice_1002.txt"))["decision"] == "rejected"


def test_a_post_without_the_token_or_from_another_site_is_refused(page, ledger):
    base, _ = page
    _, html, _ = call(base + "/")
    form = {"trace": trace_of(ledger, "invoice_1005.json"), "action": "reject", "by": "x", "note": "y"}
    assert call(base + "/resolve", {**form, "token": "wrong"})[0] == 403
    assert call(base + "/resolve", {**form, "token": token_of(html)}, {"Origin": "http://evil.example"})[0] == 403
    assert call(base + "/resolve", {**form, "token": token_of(html)}, {"Host": "evil.example"})[0] == 403
    assert ledger.resolution(form["trace"]) is None


def test_a_paid_invoice_and_a_blank_name_are_refused_with_a_reason(page, ledger):
    base, _ = page
    _, html, _ = call(base + "/")
    tok = token_of(html)
    paid = trace_of(ledger, "invoice_1001.txt")
    code, body, _ = call(base + "/resolve", {"token": tok, "trace": paid, "action": "reject", "by": "x", "note": "y"})
    assert code == 409 and "not held" in body
    held = trace_of(ledger, "invoice_1005.json")
    code, body, _ = call(base + "/resolve", {"token": tok, "trace": held, "action": "reject", "by": " ", "note": "y"})
    assert code == 409 and "Say who you are" in body
