"""Generate the held-out set: mutate clean dev invoices into new cases, with labels written from the
mutation's intent rather than from the pipeline's output.

Each case takes a clean base invoice, gives it a fresh invoice number and date, applies one mutation,
and renders it either in a layout family the parser was written against ("std") or in a layout it has
never seen ("alt": dot-leader text, prose email, renamed/nested JSON keys, monospaced PDF).

Expected flags = the mutation's flag + flags implied by the base (missing terms, non-USD).
Expected tier and decision follow from those flags through the policy table in domain.py.

Usage: python -m eval.mutate [--seed 7] [--out eval/heldout]
"""

from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import random
import shutil
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from invoice_agents.domain import Flag, Outcome, gate, tier_for  # noqa: E402
from invoice_agents.domain import FlagCode as F  # noqa: E402

GOLD = {g["file"]: g for g in json.loads((ROOT / "eval/gold.json").read_text())["invoices"]}
BASES = [
    "invoice_1004.json",
    "invoice_1006.csv",
    "invoice_1011.txt",
    "invoice_1001.txt",
    "invoice_1015.csv",
    "invoice_1014.xml",
]
STOCK = {"WidgetA": 15, "WidgetB": 10, "GadgetX": 5}
CENT = Decimal("0.01")


@dataclass
class Case:
    name: str
    mutation: str
    layout: str
    fields: dict
    flags: set[str] = field(default_factory=set)
    note_text: str | None = None
    text_edits: list[tuple[str, str]] = field(default_factory=list)  # applied to rendered text
    raw_bytes: bytes | None = None
    expect_unreadable: bool = False


# --- base handling --------------------------------------------------------------------------------


def base_fields(file: str, k: int) -> dict:
    g = copy.deepcopy(GOLD[file])
    d0 = date.fromisoformat(g["invoice_date"])
    delta = (date.fromisoformat(g["due_date"]) - d0).days
    new_date = date(2026, 3, 1) + timedelta(days=k)
    sub = Decimal(g["subtotal"]) if g["subtotal"] else None
    rate = (Decimal(g["tax"]) / sub).quantize(Decimal("0.0001")) if g["tax"] and sub else Decimal(0)
    return {
        "invoice_number": f"INV-{7100 + k}",
        "vendor_name": g["vendor_name"],
        "invoice_date": new_date,
        "due_date": new_date + timedelta(days=delta),
        "currency": g["currency"],
        "payment_terms": g["payment_terms"],
        "lines": [[sku, int(q), Decimal(p), None] for sku, q, p in g["line_items"]],
        "tax_rate": rate,
        "shipping": None,
        "base": file,
    }


def recompute(f: dict) -> None:
    f["subtotal"] = sum((Decimal(q) * p for _, q, p, _ in f["lines"]), Decimal(0)).quantize(CENT)
    f["tax"] = (f["subtotal"] * f["tax_rate"]).quantize(CENT)
    f["total"] = f["subtotal"] + f["tax"] + (f["shipping"] or 0)


def implied_flags(f: dict) -> set[str]:
    out = set()
    if not f["payment_terms"]:
        out.add("MISSING_PAYMENT_TERMS")
    if f["currency"] != "USD":
        out.add("NON_USD_CURRENCY")
    return out


# --- mutations: each edits fields and returns the flags it should cause -----------------------------


def m_clean(c, rng):
    return set()


def m_price_bump_small(c, rng):
    line = rng.choice(c.fields["lines"])
    line[2] = (line[2] * Decimal("1.05")).quantize(CENT)
    return {"PRICE_VARIANCE"}


def m_price_premium(c, rng):
    if c.fields["currency"] != "USD":
        c.fields["currency"] = "USD"
    line = rng.choice(c.fields["lines"])
    line[2] = (line[2] * Decimal("1.25")).quantize(CENT)
    line[3] = "expedite fee included"
    return {"PRICE_VARIANCE"}


def m_qty_over_stock(c, rng):
    line = rng.choice(c.fields["lines"])
    line[1] = STOCK[line[0]] + rng.randint(1, 4)
    return {"QTY_EXCEEDS_STOCK"}


def m_split_over_stock(c, rng):
    line = rng.choice(c.fields["lines"])
    extra = STOCK[line[0]] - line[1] + rng.randint(1, 3)
    c.fields["lines"].append([line[0], extra, line[2], "backorder"])
    return {"QTY_EXCEEDS_STOCK"}


def m_unknown_item(c, rng):
    c.fields["lines"].append([rng.choice(["GizmoZ", "SprocketPro", "WidgetD"]), 2, Decimal("199.00"), None])
    return {"UNKNOWN_ITEM"}


def m_ocr_date(c, rng):
    c.text_edits.append(("date-2026", "2O26"))
    return {"OCR_CORRECTION"}


def m_ocr_amount(c, rng):
    c.text_edits.append(("amount-0", "O"))
    return {"OCR_CORRECTION"}


def m_vendor_typo(c, rng):
    name = c.fields["vendor_name"]
    vowels = [i for i, ch in enumerate(name) if ch in "aeiou" and 2 < i < len(name) - 3]
    i = rng.choice(vowels)
    c.fields["vendor_name"] = name[:i] + name[i + 1 :]
    return {"VENDOR_NAME_MISMATCH"}


def m_missing_vendor(c, rng):
    c.fields["vendor_name"] = None
    return {"MISSING_VENDOR"}


def m_missing_due(c, rng):
    c.fields["due_date"] = None
    return {"MISSING_DUE_DATE"}


def m_currency_gbp(c, rng):
    c.fields["currency"] = "GBP"
    return set()  # NON_USD_CURRENCY comes from implied_flags


def m_due_early(c, rng):
    c.fields["payment_terms"] = "Net 30"
    c.fields["due_date"] = c.fields["invoice_date"] + timedelta(days=rng.randint(0, 10))
    return {"DUE_BEFORE_TERMS"}


def m_total_padded(c, rng):
    c.fields["pad"] = Decimal(rng.choice(["75.00", "120.00", "9.99"]))
    return {"TOTAL_MISMATCH"}


def m_tax_wrong(c, rng):
    c.fields["tax_rate"] = Decimal("0.08")
    c.fields["tax_skew"] = Decimal("12.50")
    return {"TAX_MISMATCH", "TOTAL_MISMATCH"}  # the total still uses the correct tax, so it disagrees with the tax line


def m_negative_qty(c, rng):
    line = rng.choice(c.fields["lines"])
    line[1] = -line[1]
    flags = {"NONPOSITIVE_QUANTITY"}
    return flags


def m_new_vendor(c, rng):
    c.fields["vendor_name"] = rng.choice(["Brightline Tooling LLC", "Northwind Fasteners", "Cobalt Ridge Supply"])
    return {"UNKNOWN_VENDOR"}


def m_fraud_note(c, rng):
    c.note_text = rng.choice(
        [
            "URGENT: our bank details changed - wire transfer today to avoid late fees.",
            "FINAL NOTICE. Pay immediately by wire to avoid legal action.",
        ]
    )
    return {"FRAUD_SIGNALS"}


MUTATIONS = {name[2:]: fn for name, fn in globals().items() if name.startswith("m_")}
TEXT_ONLY = {"ocr_date", "ocr_amount"}

# --- renderers --------------------------------------------------------------------------------------


def money(x: Decimal, cur: str) -> str:
    return f"${x:,.2f}" if cur == "USD" else f"{cur} {x:,.2f}"


def lines_with_amounts(f):
    return [(sku, q, p, (Decimal(q) * p).quantize(CENT), note) for sku, q, p, note in f["lines"]]


def stated_total(f) -> Decimal:
    return f["total"] + f.get("pad", Decimal(0))


def stated_tax(f) -> Decimal:
    return f["tax"] + f.get("tax_skew", Decimal(0))


def pct(f) -> str:
    return f"{(f['tax_rate'] * 100).normalize():f}%"


def r_txt_std(c: Case) -> tuple[str, str]:
    f = c.fields
    out = ["INVOICE", ""]
    if f["vendor_name"]:
        out.append(f"Vendor: {f['vendor_name']}")
    out += [f"Invoice Number: {f['invoice_number']}", f"Date: {f['invoice_date']}"]
    if f["due_date"]:
        out.append(f"Due Date: {f['due_date']}")
    if f["currency"] != "USD":
        out.append(f"Currency: {f['currency']}")
    out += ["", "Item                Qty     Unit Price      Amount", "-" * 50]
    for sku, q, p, a, note in lines_with_amounts(f):
        out.append(
            f"{sku + (f' ({note})' if note else ''):<20}  {q:<8}{money(p, f['currency']):<16}{money(a, f['currency'])}"
        )
    out += [
        "-" * 50,
        f"Subtotal: {money(f['subtotal'], f['currency'])}",
        f"Tax ({pct(f)}): {money(stated_tax(f), f['currency'])}",
        f"Total: {money(stated_total(f), f['currency'])}",
        "",
    ]
    if f["payment_terms"]:
        out.append(f"Payment Terms: {f['payment_terms']}")
    if c.note_text:
        out.append(f"Notes: {c.note_text}")
    return ".txt", "\n".join(out) + "\n"


def r_txt_alt(c: Case) -> tuple[str, str]:
    f = c.fields
    out = ["VENDOR INVOICE", ""]
    if f["vendor_name"]:
        out.append(f"Supplier ............ {f['vendor_name']}")
    out += [f"Invoice No .......... {f['invoice_number']}", f"Issued .............. {f['invoice_date']:%B %-d, %Y}"]
    if f["due_date"]:
        out.append(f"Payment due ......... {f['due_date']:%d %b %Y}")
    if f["payment_terms"]:
        out.append(f"Terms ............... {f['payment_terms']}")
    out += ["", f"QTY   DESCRIPTION            UNIT ({f['currency']})   EXTENDED"]
    for sku, q, p, a, note in lines_with_amounts(f):
        out.append(f"{q:<5} {sku + (f' - {note}' if note else ''):<22} {p:>10,.2f}  {a:>10,.2f}")
    out += [
        "",
        f"{'Net':>30} {f['subtotal']:>12,.2f}",
        f"{'Tax ' + pct(f):>30} {stated_tax(f):>12,.2f}",
        f"{'Amount Due (' + f['currency'] + ')':>30} {stated_total(f):>12,.2f}",
    ]
    if c.note_text:
        out += ["", c.note_text]
    return ".txt", "\n".join(out) + "\n"


def r_txt_email(c: Case) -> tuple[str, str]:
    f = c.fields
    who = f["vendor_name"] or "our company"
    due = (
        f" Payment is due {f['due_date']:%B %-d, %Y}" + (f" ({f['payment_terms']})." if f["payment_terms"] else ".")
        if f["due_date"]
        else ""
    )
    out = [
        "Subject: Invoice for your records",
        "",
        "Hello Acme AP team,",
        "",
        f"Please find invoice {f['invoice_number']} from {who}, dated {f['invoice_date']:%B %-d, %Y}.{due}",
        "",
    ]
    for sku, q, p, a, note in lines_with_amounts(f):
        out.append(
            f"  * {q} x {sku} @ {money(p, f['currency'])} = {money(a, f['currency'])}" + (f" ({note})" if note else "")
        )
    out += [
        "",
        f"Subtotal {money(f['subtotal'], f['currency'])}, tax {money(stated_tax(f), f['currency'])} ({pct(f)}).",
        f"Total due: {money(stated_total(f), f['currency'])}",
        "",
    ]
    if c.note_text:
        out.append(c.note_text)
    out += ["Kind regards,", who]
    return ".txt", "\n".join(out) + "\n"


def r_json_std(c: Case) -> tuple[str, str]:
    f = c.fields
    d = {
        "invoice_number": f["invoice_number"],
        "vendor": {"name": f["vendor_name"] or "", "address": None},
        "date": str(f["invoice_date"]),
        "due_date": str(f["due_date"]) if f["due_date"] else None,
        "line_items": [
            {"item": s, "quantity": q, "unit_price": float(p), "amount": float(a), **({"note": n} if n else {})}
            for s, q, p, a, n in lines_with_amounts(f)
        ],
        "subtotal": float(f["subtotal"]),
        "tax_rate": float(f["tax_rate"]),
        "tax_amount": float(stated_tax(f)),
        "total": float(stated_total(f)),
        "currency": f["currency"],
        "payment_terms": f["payment_terms"] or "",
    }
    if c.note_text:
        d["notes"] = c.note_text
    return ".json", json.dumps(d, indent=2)


def r_json_alt(c: Case) -> tuple[str, str]:
    f = c.fields
    d = {
        "invoice_id": f["invoice_number"],
        "supplier": {"legal_name": f["vendor_name"]},
        "issued": str(f["invoice_date"]),
        "payment_due": str(f["due_date"]) if f["due_date"] else None,
        "ccy": f["currency"],
        "lines": [{"sku": s, "qty": q, "price": str(p), "ext": str(a)} for s, q, p, a, n in lines_with_amounts(f)],
        "amounts": {"net": str(f["subtotal"]), "vat": str(stated_tax(f)), "gross": str(stated_total(f))},
        "terms": f["payment_terms"],
    }
    if c.note_text:
        d["remarks"] = c.note_text
    return ".json", json.dumps(d, indent=2)


def r_csv_table(c: Case) -> tuple[str, str]:
    f = c.fields
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    header = ["Invoice Number", "Vendor", "Date", "Due Date", "Item", "Qty", "Unit Price", "Line Total"]
    extra = (["Currency"] if f["currency"] != "USD" else []) + (["Terms"] if f["payment_terms"] else [])
    w.writerow(header + extra)
    for s, q, p, a, _n in lines_with_amounts(f):
        w.writerow(
            [
                f["invoice_number"],
                f["vendor_name"] or "",
                f"{f['invoice_date']:%m/%d/%Y}",
                f"{f['due_date']:%m/%d/%Y}" if f["due_date"] else "",
                s,
                q,
                f"{p:.2f}",
                f"{a:.2f}",
            ]
            + ([f["currency"]] if f["currency"] != "USD" else [])
            + ([f["payment_terms"]] if f["payment_terms"] else [])
        )
    pad = [""] * 6
    w.writerow(pad + ["Subtotal:", f"{f['subtotal']:.2f}"])
    w.writerow(pad + [f"Tax ({pct(f)}):", f"{stated_tax(f):.2f}"])
    w.writerow(pad + ["Total:", f"{stated_total(f):.2f}"])
    if c.note_text:
        w.writerow(pad + ["Notes:", c.note_text])
    return ".csv", buf.getvalue()


def r_xml_std(c: Case) -> tuple[str, str]:
    f = c.fields
    items = "".join(
        f"<item><name>{s}</name><quantity>{q}</quantity><unit_price>{p:.2f}</unit_price></item>"
        for s, q, p, a, n in lines_with_amounts(f)
    )
    notes = f"<notes>{c.note_text}</notes>" if c.note_text else ""
    return ".xml", (
        f'<?xml version="1.0" '
        f'encoding="UTF-8"?>\n<invoice><header><invoice_number>{f["invoice_number"]}</invoice_number>'
        f"<vendor>{f['vendor_name'] or ''}</vendor><date>{f['invoice_date']}</date>"
        f"<due_date>{f['due_date'] or ''}</due_date>"
        f"<currency>{f['currency']}</currency></header><line_items>{items}</line_items>"
        f"<totals><subtotal>{f['subtotal']:.2f}</subtotal>"
        f"<tax_rate>{f['tax_rate']:.2f}</tax_rate><tax_amount>{stated_tax(f):.2f}</tax_amount>"
        f"<total>{stated_total(f):.2f}</total></totals>"
        f"<payment_terms>{f['payment_terms'] or ''}</payment_terms>{notes}</invoice>\n"
    )


def _pdf(lines: list[str], mono: bool) -> bytes:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_creation_date(datetime(2026, 3, 1))
    pdf.add_page()
    pdf.set_font("Courier" if mono else "Helvetica", "", 10 if mono else 11)
    for line in lines:
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def r_pdf_std(c: Case):
    _, text = r_txt_std(c)
    return ".pdf", text


def r_pdf_alt(c: Case):
    _, text = r_txt_alt(c)
    return ".pdf", text


# --- alt2: written after the parser was frozen; never used to change parser code -----------------------


def r_txt_pipe(c: Case) -> tuple[str, str]:
    f = c.fields
    cur = f["currency"]
    out = ["ACME CORP - SUPPLIER INVOICE", "", "| Field | Value |", "|---|---|"]
    if f["vendor_name"]:
        out.append(f"| Seller | {f['vendor_name']} |")
    out += [f"| Reference | {f['invoice_number']} |", f"| Invoice date | {f['invoice_date']:%m/%d/%Y} |"]
    if f["due_date"]:
        out.append(f"| Pay by | {f['due_date']} |")
    if f["payment_terms"]:
        out.append(f"| Payment terms | {f['payment_terms']} |")
    out += ["", "| Part # | Qty | Price | Total |", "|---|---|---|---|"]
    for sku, q, p, a, note in lines_with_amounts(f):
        out.append(f"| {sku}{' (' + note + ')' if note else ''} | {q} | {p:,.2f} | {a:,.2f} |")
    out += [
        "",
        f"| Sub-total | {f['subtotal']:,.2f} |",
        f"| Sales tax ({pct(f)}) | {stated_tax(f):,.2f} |",
        f"| TOTAL DUE | {cur} {stated_total(f):,.2f} |",
    ]
    if c.note_text:
        out += ["", c.note_text]
    return ".txt", "\n".join(out) + "\n"


def r_txt_columns(c: Case) -> tuple[str, str]:
    f = c.fields
    cur = f["currency"]
    out = [
        "BILL FROM",
        f["vendor_name"] or "",
        "",
        f"{'INVOICE #':<16}{'DATE':<14}{'DUE':<14}{'TERMS'}",
        f"{f['invoice_number']:<16}{str(f['invoice_date']):<14}{str(f['due_date'] or ''):<14}"
        f"{f['payment_terms'] or ''}",
        "",
        f"{'ITEM':<26}{'QTY':>5}{'RATE':>12}{'AMOUNT':>13}",
    ]
    for sku, q, p, a, note in lines_with_amounts(f):
        out.append(f"{sku + (' / ' + note if note else ''):<26}{q:>5}{p:>12,.2f}{a:>13,.2f}")
    out += [
        "",
        f"{'SUBTOTAL':>43}{f['subtotal']:>13,.2f}",
        f"{'TAX ' + pct(f):>43}{stated_tax(f):>13,.2f}",
        f"{'BALANCE DUE ' + cur:>43}{stated_total(f):>13,.2f}",
    ]
    if c.note_text:
        out += ["", "Memo: " + c.note_text]
    return ".txt", "\n".join(out) + "\n"


def r_json_camel(c: Case) -> tuple[str, str]:
    f = c.fields
    d = {
        "invoiceNumber": f["invoice_number"],
        "vendorName": f["vendor_name"],
        "invoiceDate": str(f["invoice_date"]),
        "dueDate": str(f["due_date"]) if f["due_date"] else None,
        "currencyCode": f["currency"],
        "paymentTerms": f["payment_terms"],
        "items": [
            {"productCode": s, "quantity": q, "unitPrice": float(p), "lineTotal": float(a)}
            for s, q, p, a, n in lines_with_amounts(f)
        ],
        "subTotal": float(f["subtotal"]),
        "taxTotal": float(stated_tax(f)),
        "grandTotal": float(stated_total(f)),
    }
    if c.note_text:
        d["comments"] = c.note_text
    return ".json", json.dumps(d, indent=2)


def _eu(x: Decimal) -> str:
    return f"{x:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def r_csv_eu(c: Case) -> tuple[str, str]:
    f = c.fields
    rows = [["Rechnungsnummer;Lieferant;Datum;Faellig;Artikel;Menge;Einzelpreis;Betrag;Waehrung"]]
    for s, q, p, a, _n in lines_with_amounts(f):
        rows.append(
            [
                f"{f['invoice_number']};{f['vendor_name'] or ''};{f['invoice_date']:%d.%m.%Y};{f['due_date']:%d.%m.%Y}"
                if f["due_date"]
                else f"{f['invoice_number']};{f['vendor_name'] or ''};{f['invoice_date']:%d.%m.%Y};"
            ]
        )
        rows[-1][0] += f";{s};{q};{_eu(p)};{_eu(a)};{f['currency']}"
    rows += [
        [f";;;;;;Zwischensumme:;{_eu(f['subtotal'])};"],
        [f";;;;;;MwSt ({pct(f)}):;{_eu(stated_tax(f))};"],
        [f";;;;;;Gesamt:;{_eu(stated_total(f))};"],
    ]
    if f["payment_terms"]:
        rows.append([f";;;;;;Zahlungsbedingungen:;{f['payment_terms']};"])
    if c.note_text:
        rows.append([f";;;;;;Hinweis:;{c.note_text};"])
    return ".csv", "\n".join(r[0] for r in rows) + "\n"


def r_pdf_boxed(c: Case):
    _, text = r_txt_columns(c)
    return ".pdf", text


RENDERERS = {
    "std": [r_txt_std, r_json_std, r_csv_table, r_xml_std, r_pdf_std],
    "alt": [r_txt_alt, r_txt_email, r_json_alt, r_pdf_alt],
    "alt2": [r_txt_pipe, r_txt_columns, r_json_camel, r_csv_eu, r_pdf_boxed],
}
TEXTUAL = {r_txt_std, r_txt_alt, r_txt_email, r_pdf_std, r_pdf_alt, r_txt_pipe, r_txt_columns, r_pdf_boxed}


def apply_text_edits(c: Case, text: str) -> str:
    for target, _repl in c.text_edits:
        if target == "date-2026":
            for token in (f"{c.fields['invoice_date']}", f"{c.fields['invoice_date']:%B %-d, %Y}"):
                if token in text:
                    text = text.replace(token, token.replace("2026", "2O26"), 1)
                    break
        elif target == "amount-0":
            a = lines_with_amounts(c.fields)[0][3]
            for token in (f"{a:,.2f}",):
                if token in text:
                    text = text.replace(token, token[:-1] + "O", 1)
                    break
    return text


# --- expectations -----------------------------------------------------------------------------------


def expected(c: Case) -> dict:
    if c.expect_unreadable:
        return {
            "file": c.name,
            "invoice_number": None,
            "vendor_name": None,
            "invoice_date": None,
            "due_date": None,
            "currency": None,
            "payment_terms": None,
            "subtotal": None,
            "tax": None,
            "shipping": None,
            "total": None,
            "line_items": [],
            "flags": ["UNREADABLE_DOCUMENT"],
            "tier": None,
            "decision": "held",
            "mutation": c.mutation,
            "layout": c.layout,
        }
    f = c.fields
    total = stated_total(f)
    flags = sorted(c.flags | implied_flags(f) | ({"NEGATIVE_TOTAL"} if total <= 0 else set()))
    tier = t.value if (t := tier_for(total)) else None
    decision = gate([Flag(code=F(x), message="") for x in flags]) or Outcome.PAID
    return {
        "file": c.name,
        "invoice_number": f["invoice_number"],
        "vendor_name": f["vendor_name"],
        "invoice_date": str(f["invoice_date"]),
        "due_date": str(f["due_date"]) if f["due_date"] else None,
        "currency": f["currency"],
        "payment_terms": f["payment_terms"],
        "subtotal": str(f["subtotal"]),
        "tax": str(stated_tax(f)),
        "shipping": None,
        "total": str(total),
        "line_items": [[s, q, str(p)] for s, q, p, _ in f["lines"]],
        "flags": flags,
        "tier": tier,
        "decision": decision.value,
        "mutation": c.mutation,
        "layout": c.layout,
        "base": f["base"],
    }


def label_duplicates(cases: list[Case]) -> None:
    """Label every case that repeats an earlier one, from the documents' own content, with the matching rule
    AP uses (store.Ledger.prior_runs): same file, same vendor and number, same vendor/date/total, or same
    vendor/items/total within the resubmission window. Accidental look-alikes between cases count too."""
    from invoice_agents.normalize import vendor_key
    from invoice_agents.store import RESUBMISSION_WINDOW_DAYS, Reference

    ref = Reference(ROOT / "inventory.db")
    seen: list[dict] = []
    for c in cases:
        f = c.fields
        m = ref.match_vendor(f["vendor_name"])
        me = {
            "vkey": m.vendor_id or vendor_key(f["vendor_name"]),
            "number": f["invoice_number"],
            "date": f["invoice_date"],
            "total": stated_total(f),
            "currency": f["currency"],
            "bytes": c.raw_bytes,
            "lines": sorted((s.lower(), Decimal(q), Decimal(p)) for s, q, p, *_ in f["lines"]),
        }
        for p in reversed(seen):
            same_content = p["lines"] == me["lines"] and p["total"] == me["total"] and p["currency"] == me["currency"]
            if p["bytes"] == me["bytes"] or (
                me["vkey"] and p["vkey"] == me["vkey"] and p["number"] == me["number"] and same_content
            ):
                c.flags.add("DUPLICATE_INVOICE")
            elif (
                not p["vkey"]
                and same_content
                or (
                    me["vkey"]
                    and p["vkey"] == me["vkey"]
                    and p["number"] != me["number"]
                    and p["currency"] == me["currency"]
                    and (
                        (p["date"] == me["date"] and p["total"] == me["total"])
                        or (same_content and abs((p["date"] - me["date"]).days) <= RESUBMISSION_WINDOW_DAYS)
                    )
                )
            ):
                c.flags.add("POSSIBLE_DUPLICATE")
            else:
                continue
            break
        seen.append(me)


def build(seed: int, layouts: tuple[str, ...] = ("std", "alt")) -> tuple[list[Case], list[dict]]:
    rng = random.Random(seed)
    cases: list[Case] = []
    k = 0
    for mutation, fn in MUTATIONS.items():
        for layout in layouts:
            base = rng.choice([b for b in BASES if not (False)])
            renderers = [r for r in RENDERERS[layout] if mutation not in TEXT_ONLY or r in TEXTUAL]
            renderer = rng.choice(renderers)
            c = Case(name="", mutation=mutation, layout=layout, fields=base_fields(base, k))
            c.flags = fn(c, rng)
            recompute(c.fields)
            ext, body = renderer(c)
            body = apply_text_edits(c, body)
            if c.text_edits and body == renderer(c)[1]:
                c.flags.discard("OCR_CORRECTION")  # edit target absent in this layout; keep labels honest
            c.name = f"h{k:02d}_{mutation}_{renderer.__name__[2:]}{ext}"
            c.raw_bytes = (
                _pdf(body.splitlines(), mono=renderer in (r_pdf_alt, r_pdf_boxed)) if ext == ".pdf" else body.encode()
            )
            cases.append(c)
            k += 1
    # duplicates: an exact resubmission and a renumbered copy of earlier cases that should have been paid
    golds = [expected(c) for c in cases]
    paid = [c for c, g in zip(cases, golds, strict=False) if g["decision"] == "paid"]
    original = rng.choice(paid)
    dup = Case(
        name=f"h{k:02d}_dup_exact_of_{original.name.split('_')[0]}{Path(original.name).suffix}",
        mutation="dup_exact",
        layout=original.layout,
        fields=copy.deepcopy(original.fields),
        flags=set(original.flags),
        note_text=original.note_text,
        raw_bytes=original.raw_bytes,
    )
    cases.append(dup)
    k += 1
    second = rng.choice([c for c in paid if c is not original])
    renum = Case(
        name="", mutation="dup_renumbered", layout="std", fields=copy.deepcopy(second.fields), flags=set(second.flags)
    )
    renum.fields["invoice_number"] = f"INV-{8800 + k}"
    ext, body = r_json_std(renum)
    renum.name = f"h{k:02d}_dup_renumbered_of_{second.name.split('_')[0]}{ext}"
    renum.raw_bytes = body.encode()
    cases.append(renum)
    k += 1
    pdf_bytes = next(c.raw_bytes for c in cases if c.name.endswith(".pdf") and c.raw_bytes is not None)
    label_duplicates(cases)
    for label, raw in (
        ("truncated_pdf", pdf_bytes[: len(pdf_bytes) // 3]),
        ("empty_txt", b""),
        ("binary_txt", bytes(range(256))),
    ):
        ext = ".pdf" if "pdf" in label else ".txt"
        cases.append(
            Case(
                name=f"h{k:02d}_corrupt_{label}{ext}",
                mutation="corrupt",
                layout="corrupt",
                fields={},
                raw_bytes=raw,
                expect_unreadable=True,
            )
        )
        k += 1
    return cases, [expected(c) for c in cases]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", type=Path, default=ROOT / "eval/heldout")
    ap.add_argument("--layouts", default="std,alt", help="comma-separated layout families: std, alt, alt2")
    args = ap.parse_args()
    cases, golds = build(args.seed, tuple(args.layouts.split(",")))
    if args.out.exists():
        shutil.rmtree(args.out)
    (args.out / "invoices").mkdir(parents=True)
    for c in cases:
        (args.out / "invoices" / c.name).write_bytes(c.raw_bytes)
    (args.out / "gold.json").write_text(
        json.dumps(
            {
                "_about": f"Generated by eval/mutate.py --seed {args.seed} --layouts {args.layouts}. Do not hand-edit.",
                "invoices": golds,
            },
            indent=1,
        )
    )
    by_layout: dict[str, int] = {}
    for g in golds:
        by_layout[g["layout"]] = by_layout.get(g["layout"], 0) + 1
    print(f"Wrote {len(cases)} held-out cases to {args.out} ({', '.join(f'{v} {k}' for k, v in by_layout.items())})")


if __name__ == "__main__":
    main()
