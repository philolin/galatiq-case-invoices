"""What changes if inventory were drawn down across the batch instead of checked per invoice.

Reads eval/gold.json, walks the invoices in file order, and draws down only the invoices the gold
pays (a held, rejected or flipped invoice consumes nothing). Prints the running stock and which paid
invoices would flip to held. Usage: python scripts/stock_drawdown.py
"""

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STOCK = {"WidgetA": 15, "WidgetB": 10, "GadgetX": 5}

used: Counter = Counter()
for g in json.loads((ROOT / "eval/gold.json").read_text())["invoices"]:
    if g["decision"] != "paid":
        continue
    billed = Counter()
    for sku, qty, _ in g["line_items"]:
        if sku in STOCK:
            billed[sku] += int(qty)
    over = {s: f"{used[s] + q}/{STOCK[s]}" for s, q in billed.items() if used[s] + q > STOCK[s]}
    if not over:
        used += billed  # a held invoice consumes nothing
    print(
        f"{g['file']:<22} billed {dict(billed)}  cumulative {dict(used)}  "
        f"{'FLIPS to held: ' + str(over) if over else 'still fits'}"
    )
