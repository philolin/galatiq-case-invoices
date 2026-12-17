"""What a reader sees on the results page: due words, plain details, filters, and the fixed copy."""

import re
from datetime import date

from conftest import INVOICES

import dashboard

BATCH = sorted(INVOICES.iterdir())


def page(pipeline, ledger, today=date(2026, 2, 1)):
    pipeline.run_batch(BATCH)
    return dashboard.render(ledger, today=today)


def visible(html: str) -> str:
    """The page with every Technical details block cut out, and tags removed."""
    html = re.sub(r"<details class='full tech'.*?</details>", "", html, flags=re.S)
    html = re.sub(r"<script>.*?</script>|<style>.*?</style>", "", html, flags=re.S)
    return re.sub(r"<[^>]+>", " ", html)


def test_due_date_says_how_far_off_or_late(pipeline, ledger):
    html = page(pipeline, ledger)
    assert "Jan 30, 2026 (2 days overdue)" in html  # invoice_1002, held
    assert "Feb 22, 2026 (due in 21 days)" in html  # invoice_1004 pair, held
    assert "Jan 20, 2026</td>" in html  # a rejected invoice shows the date only


def test_codes_and_commands_live_in_technical_details(pipeline, ledger):
    html = page(pipeline, ledger)
    text = visible(html)
    for bad in ("QTY_EXCEEDS_STOCK", "policy:gate", "needs_human", "--replay", "python main.py"):
        assert bad not in text, bad
    assert html.count("data-testid='technical'") == 20
    assert "QTY_EXCEEDS_STOCK" in html and "python main.py --replay" in html


def test_filters_offer_outcome_and_team_and_tag_every_row(pipeline, ledger):
    html = page(pipeline, ledger)
    assert "id='f-outcome'" in html and "id='f-team'" in html and "<option>Purchasing</option>" in html
    assert len(re.findall(r"<tr class='[a-z]+' data-file=[^>]*data-view='[a-z]+' data-team='[^']+'", html)) == 20


def test_copy_has_no_contradiction_and_names_the_direction(pipeline, ledger):
    text = visible(page(pipeline, ledger))
    assert "too little" not in text and "too much" not in text
    assert "lower than it should be" in text  # invoice_1007, $110 under
    assert "Ask the vendor to resend a normal invoice" not in text
    assert "Find out who sent it" in text and "Ask the sender to resend" in text  # invoice_1009
