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
