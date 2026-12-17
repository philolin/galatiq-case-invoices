"""Create inventory.db: the reference data every agent reads (inventory and vendor master).

Re-running rebuilds it from scratch, so the file always matches this script.
Usage: python seed_inventory.py [--db inventory.db]
"""
import argparse
import sqlite3
from pathlib import Path

# The README's minimum rows, extended with catalog prices so validation can check price variance.
INVENTORY = [
    # item, stock, unit_price, category
    ("WidgetA", 15, "250.00", "widget"),
    ("WidgetB", 10, "500.00", "widget"),
    ("GadgetX", 5, "750.00", "gadget"),
    ("FakeItem", 0, None, "unknown"),
]

# Approved vendors. Fraudster LLC and NoProd Industries are deliberately absent: they are new or unknown.
VENDORS = [
    # vendor_id, legal name, default currency, aliases
    ("V001", "Widgets Inc.", "USD", []),
    ("V002", "Gadgets Co.", "USD", []),
    ("V003", "Precision Parts Ltd.", "USD", []),
    ("V004", "Global Supply Chain Partners", "USD", []),
    ("V005", "Acme Industrial Supplies", "USD", []),
    ("V006", "MegaWidgets Corp", "USD", []),
    ("V007", "Consolidated Materials Group", "USD", []),
    ("V008", "Summit Manufacturing Co.", "USD", []),
    ("V009", "QuickShip Distributors", "USD", ["FastShip Ltd."]),
    ("V010", "Atlas Industrial Supply", "USD", []),
    ("V011", "Reliable Components Inc.", "USD", []),
    ("V012", "TechParts International", "EUR", []),
]


def seed(db_path: Path) -> None:
    db_path.unlink(missing_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE inventory (item TEXT PRIMARY KEY, stock INTEGER NOT NULL CHECK (stock >= 0),
                                    unit_price TEXT, category TEXT);
            CREATE TABLE vendors (vendor_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, currency TEXT NOT NULL);
            CREATE TABLE vendor_aliases (alias TEXT PRIMARY KEY, vendor_id TEXT NOT NULL REFERENCES vendors(vendor_id));
        """)
        conn.executemany("INSERT INTO inventory VALUES (?, ?, ?, ?)", INVENTORY)
        conn.executemany("INSERT INTO vendors VALUES (?, ?, ?)", [(v[0], v[1], v[2]) for v in VENDORS])
        conn.executemany("INSERT INTO vendor_aliases VALUES (?, ?)", [(a, v[0]) for v in VENDORS for a in v[3]])
    print(f"Seeded {db_path}: {len(INVENTORY)} inventory items, {len(VENDORS)} vendors")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=Path(__file__).parent / "inventory.db")
    seed(parser.parse_args().db)
