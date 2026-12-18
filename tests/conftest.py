import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from invoice_agents.orchestrator import Pipeline  # noqa: E402
from invoice_agents.store import Ledger, Reference  # noqa: E402
from seed_inventory import seed  # noqa: E402

INVOICES = ROOT / "data" / "invoices"


@pytest.fixture
def inventory(tmp_path) -> Path:
    path = tmp_path / "inventory.db"
    seed(path)
    return path


@pytest.fixture
def ledger(tmp_path) -> Ledger:
    return Ledger(tmp_path / "state.db")


@pytest.fixture
def pipeline(inventory, ledger) -> Pipeline:
    return Pipeline(Reference(inventory), ledger, llm=None)


@pytest.fixture
def big_invoice(tmp_path) -> Path:
    """A $30,000 invoice held for a price 12 times the catalog's: over the CFO tier, so paying it needs two people."""
    path = tmp_path / "invoice_big.txt"
    path.write_text(
        "INVOICE #INV-9001\n\nBill To: Acme Corp Manufacturing Division\n\nVendor: Consolidated Materials Group\n"
        "Date: January 27, 2026\nDue Date: February 26, 2026\n\nDescription   Qty   Rate   Amount\n"
        "WidgetA   10   $3,000.00   $30,000.00\n\nSubtotal: $30,000.00\nTOTAL: $30,000.00\n\nPayment Terms: Net 30\n"
    )
    return path
