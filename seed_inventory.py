"""Create inventory.db: the reference data every agent reads (inventory and vendor master).

Re-running rebuilds it from scratch, so the file always matches this script.
Usage: python seed_inventory.py [--db inventory.db]
"""

import argparse
import contextlib
import os
import sqlite3
from pathlib import Path

# The README's minimum rows, extended with catalog prices so validation can check price variance, and with a part code
# per product (an assumption: the case names none) so an invoice that bills by part number can still be matched.
INVENTORY = [
    # item, stock, unit_price, category, part code
    ("WidgetA", 15, "250.00", "widget", "WA-100"),
    ("WidgetB", 10, "500.00", "widget", "WB-200"),
    ("GadgetX", 5, "750.00", "gadget", "GX-300"),
    ("FakeItem", 0, None, "unknown", None),
]

# Approved vendors. The case ships no vendor master, so this list is an assumption: every vendor named on a sample
# invoice except Fraudster LLC and NoProd Industries, which are deliberately absent as new or unknown.
# No former names: an alias copied from the invoice it would approve proves nothing.
VENDORS = [
    # vendor_id, legal name, default currency
    ("V001", "Widgets Inc.", "USD"),
    ("V002", "Gadgets Co.", "USD"),
    ("V003", "Precision Parts Ltd.", "USD"),
    ("V004", "Global Supply Chain Partners", "USD"),
    ("V005", "Acme Industrial Supplies", "USD"),
    ("V006", "MegaWidgets Corp", "USD"),
    ("V007", "Consolidated Materials Group", "USD"),
    ("V008", "Summit Manufacturing Co.", "USD"),
    ("V009", "QuickShip Distributors", "USD"),
    ("V010", "Atlas Industrial Supply", "USD"),
    ("V011", "Reliable Components Inc.", "USD"),
    ("V012", "TechParts International", "EUR"),
]


def seed(db_path: Path) -> None:
    """Build the file beside the target and rename it into place, so a reader never sees a half-built one."""
    tmp = db_path.with_name(f".{db_path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    with contextlib.closing(sqlite3.connect(tmp)) as conn, conn:
        conn.executescript("""
            CREATE TABLE inventory (item TEXT PRIMARY KEY, stock INTEGER NOT NULL CHECK (stock >= 0),
                                    unit_price TEXT, category TEXT, code TEXT UNIQUE);
            CREATE TABLE vendors (vendor_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, currency TEXT NOT NULL);
        """)
        conn.executemany("INSERT INTO inventory VALUES (?, ?, ?, ?, ?)", INVENTORY)
        conn.executemany("INSERT INTO vendors VALUES (?, ?, ?)", VENDORS)
    for stale in ("-journal", "-wal", "-shm"):  # left by an old file; they would be replayed into the new one
        Path(f"{db_path}{stale}").unlink(missing_ok=True)
    os.replace(tmp, db_path)
    print(f"Seeded {db_path}: {len(INVENTORY)} inventory items, {len(VENDORS)} vendors")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=Path(__file__).parent / "inventory.db")
    seed(parser.parse_args().db)
