"""Compare PDF text extractors on the three committed PDFs against eval/gold.json.

row_integrity: share of gold line items whose SKU, quantity and unit price land on one text line.
value_recall: share of header values (invoice number digits, vendor, total; dates differ in format so are left out) found in the text.
"""
import json
import re
import sys
import time
from pathlib import Path

import pdfplumber
import pymupdf
import pypdf

ROOT = Path(__file__).resolve().parent.parent
GOLD = {g["file"]: g for g in json.loads((ROOT / "eval/gold.json").read_text())["invoices"]}


def plumber(path):
    with pdfplumber.open(path) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


def plumber_layout(path):
    with pdfplumber.open(path) as pdf:
        return "\n".join(p.extract_text(layout=True) or "" for p in pdf.pages)


def mupdf(path):
    return "\n".join(page.get_text() for page in pymupdf.open(path))


def mupdf_sorted(path):
    return "\n".join(page.get_text(sort=True) for page in pymupdf.open(path))


def pypdf_text(path):
    return "\n".join(p.extract_text() for p in pypdf.PdfReader(path).pages)


def pypdf_layout(path):
    return "\n".join(p.extract_text(extraction_mode="layout") for p in pypdf.PdfReader(path).pages)


EXTRACTORS = {"pdfplumber": plumber, "pdfplumber-layout": plumber_layout, "pymupdf": mupdf,
              "pymupdf-sort": mupdf_sorted, "pypdf": pypdf_text, "pypdf-layout": pypdf_layout}


def squash(s):
    return re.sub(r"[\s,$]", "", s).replace("O", "0").lower()


def score(text, gold):
    lines = [squash(l) for l in text.splitlines()]
    rows = 0
    for sku, qty, price in gold["line_items"]:
        p = price.rstrip("0").rstrip(".")
        if any(re.sub(r"(?<=[a-z])(?=[a-z])", "", sku.lower()) in l.replace(" ", "") and str(qty) in l and p in l for l in lines):
            rows += 1
    flat = squash(text)
    values = [gold["invoice_number"][-4:], gold["vendor_name"], gold["total"]]
    found = sum(squash(v) in flat for v in values if v)
    return rows / len(gold["line_items"]), found / sum(1 for v in values if v)


print(f"{'extractor':<18} {'row_integrity':>13} {'value_recall':>12} {'ms/pdf':>8}")
for name, fn in EXTRACTORS.items():
    rows = recall = 0.0
    t0 = time.perf_counter()
    files = sorted(f for f in GOLD if f.endswith(".pdf"))
    for f in files:
        r, v = score(fn(ROOT / "data/invoices" / f), GOLD[f])
        rows += r
        recall += v
    ms = (time.perf_counter() - t0) * 1000 / len(files)
    print(f"{name:<18} {rows/len(files):>13.3f} {recall/len(files):>12.3f} {ms:>8.1f}")
