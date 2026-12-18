"""Ingestion: file bytes -> Document -> one or more Invoices.

The file's content decides how it is read, not its extension: a PDF saved as .txt is still a PDF, and a JSON
invoice saved as .txt is still JSON. Text is decoded from UTF-8, UTF-8 with a BOM, or UTF-16, and line endings
are normalized.

Every text layout (key/value lines, dot leaders, pipe or HTML tables, fixed-width columns, CSV, an email body)
is first turned into rows of cells. One interpreter then reads the rows: a row whose cells are column headings
starts a line-item table, a row that starts with a known label sets a field, and prose sentences are matched last.
That keeps each new layout a matter of cell splitting rather than a new parser.
"""

from __future__ import annotations

from ..domain import Invoice
from .document import Document, UnreadableDocument, read_document
from .structured import _from_mapping, parse_csv, parse_json, parse_xml
from .text import _split_invoices, parse_text

__all__ = [
    "Document",
    "UnreadableDocument",
    "_from_mapping",
    "parse",
    "parse_csv",
    "parse_json",
    "parse_text",
    "parse_xml",
    "read_document",
]


def parse(doc: Document) -> list[Invoice]:
    """Every invoice in the document, in order. Most documents hold one."""
    if doc.kind == "json":
        invoices = parse_json(doc)
    elif doc.kind == "csv":
        invoices = [parse_csv(doc)]
    elif doc.kind == "xml":
        invoices = [parse_xml(doc)]
    else:
        parts = _split_invoices(doc.text)
        invoices = [parse_text(p) for p in parts]
        if len(invoices) > 1 and not all(inv.invoice_number and inv.total is not None for inv in invoices):
            whole = parse_text(doc.text)
            whole.unparsed["document"] = f"{len(parts)} invoice numbers, but not every one has its own total"
            invoices = [whole]
    if len(invoices) > 1:
        for i, inv in enumerate(invoices, 1):
            inv.part = i
    return invoices
