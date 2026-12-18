"""Every unit price must match the catalog exactly (owner's rule, 2026-12-18): a cent over or a discount below holds."""

import pytest

from invoice_agents.domain import FlagCode, Outcome
from invoice_agents.orchestrator import Pipeline
from invoice_agents.store import Reference

BODY = """INVOICE
Vendor: Widgets Inc.
Invoice Number: INV-{n}
Date: 2026-11-21
Due Date: 2026-12-21

Items:
  WidgetA    qty: 2     unit price: ${price}

Subtotal: ${total}
Tax (0%): $0.00
Total Amount: ${total}

Payment Terms: Net 30
"""


def run(inventory, ledger, tmp_path, price: str):
    total = f"{2 * float(price):.2f}"
    path = tmp_path / "inv.txt"
    path.write_text(BODY.format(n=8100, price=price, total=total))
    return Pipeline(Reference(inventory), ledger).run(path)


@pytest.mark.parametrize("price, side", [("250.01", "above"), ("275.00", "above"), ("237.50", "below")])
def test_a_price_off_catalog_by_any_amount_is_held(inventory, ledger, tmp_path, price, side):
    r = run(inventory, ledger, tmp_path, price)
    flags = [f for f in r.flags if f.code is FlagCode.PRICE_VARIANCE]
    assert r.outcome is Outcome.HELD and r.payment is None
    assert flags and side in flags[0].message


def test_the_catalog_price_is_paid(inventory, ledger, tmp_path):
    assert run(inventory, ledger, tmp_path, "250.00").outcome is Outcome.PAID
