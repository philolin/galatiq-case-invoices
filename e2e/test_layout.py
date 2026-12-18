"""The results page never scrolls sideways, at the widths a reader's screen has, served or exported."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

import dashboard
from invoice_agents.orchestrator import Pipeline
from invoice_agents.store import Ledger, Reference
from seed_inventory import seed

INVOICES = Path(__file__).resolve().parents[1] / "data" / "invoices"
WIDTHS = (1280, 1366, 1440, 390)
# The page asks for system-ui; a machine without it falls back to whatever it has. DejaVu Sans is the wide fallback on
# Ubuntu CI runners, where the table once overflowed while it fit locally.
FONTS = (None, "DejaVu Sans")


@pytest.fixture(scope="module")
def page_html(tmp_path_factory) -> str:
    tmp = tmp_path_factory.mktemp("layout")
    seed(tmp / "inventory.db")
    ledger = Ledger(tmp / "state.db")
    Pipeline(Reference(tmp / "inventory.db"), ledger, llm=None).run_batch(sorted(INVOICES.iterdir()))
    return dashboard.render(ledger, None, live=dashboard.Live("t", None))


@pytest.mark.parametrize("font", FONTS)
@pytest.mark.parametrize("width", WIDTHS)
def test_the_page_is_exactly_as_wide_as_the_screen(page_html, tmp_path, width, font):
    html = tmp_path / "page.html"
    forced = f"<style>body{{font-family:'{font}' !important}}</style></head>" if font else "</head>"
    html.write_text(page_html.replace("</head>", forced, 1))
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(html.as_uri())
        scroll, client = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        table = page.evaluate(
            "(() => {const q = document.querySelector('table.queue').getBoundingClientRect();"
            " const m = document.querySelector('main'); const c = getComputedStyle(m);"
            " return [q.right, m.getBoundingClientRect().right - parseFloat(c.paddingRight)];})()"
        )
        page.evaluate("location.hash = document.querySelector('.inv[data-file=\"invoice_1013.json\"]').id")
        reading = page.evaluate("[document.documentElement.scrollWidth, document.documentElement.clientWidth]")
        browser.close()
    assert scroll == client == width
    assert reading == [width, width]  # one invoice beside its original file fits too
    assert table[0] <= table[1] + 1  # the table also stays inside the page's own column
