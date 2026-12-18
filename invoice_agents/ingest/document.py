"""Reading bytes: decode a file by its content, not its extension, into a Document."""

from __future__ import annotations

import csv
import email
import email.policy
import hashlib
import html
import io
import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class UnreadableDocument(Exception):
    """The file exists but yields no text or structure we can read."""


@dataclass(frozen=True)
class Document:
    path: Path
    kind: str  # json | csv | xml | text | pdf
    sha256: str
    text: str
    data: Any = None


def read_document(path: Path) -> Document:
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not raw.strip(b" \t\r\n\x00\xef\xbb\xbf\xff\xfe"):
        raise UnreadableDocument("file is empty")
    if b"%PDF-" in raw[:1024]:
        return Document(path, "pdf", digest, _pdf_text(raw))
    text = _decode(raw)
    suffix = path.suffix.lower()
    if suffix == ".eml" or re.match(r"(?:[\w-]+:.*\n)*?(?:MIME-Version|Content-Type):", text, re.I):
        text = _email_body(raw)
    stripped = text.lstrip()
    if stripped[:1] in "{[":
        try:
            return Document(path, "json", digest, text, json.loads(text))
        except json.JSONDecodeError as e:
            if suffix == ".json":
                raise UnreadableDocument(f"invalid JSON: {e}") from e
    if stripped.startswith("<?xml") or re.match(r"<(invoice|Invoice|creditnote|CreditNote)\b", stripped):
        try:
            return Document(path, "xml", digest, text, ET.fromstring(text.encode()))
        except ET.ParseError as e:
            raise UnreadableDocument(f"invalid XML: {e}") from e
    if (outline := _outline(text)) is not None:
        return Document(path, "json", digest, text, outline)
    if suffix == ".csv" or _looks_like_csv(text):
        delimiter = ";" if text.count(";") > text.count(",") else ","
        return Document(path, "csv", digest, text, list(csv.reader(io.StringIO(text), delimiter=delimiter)))
    return Document(path, "text", digest, text)


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif raw.count(b"\x00") > len(raw) // 4 and len(raw) > 8:  # UTF-16 written without a byte-order mark
        text = raw.decode("utf-16-le" if raw[1:2] == b"\x00" else "utf-16-be", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    if "\x00" in text or sum(not (c.isprintable() or c in "\n\r\t\f") for c in text) > len(text) // 10:
        raise UnreadableDocument("binary content in a text file")
    return text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")


_OUTLINE_LINE = re.compile(r"^( *)(- )?([A-Za-z_][\w ]{0,30}?):(?: +(\S.*))?$|^( *)- +(\S.*)$")


def _outline(text: str) -> dict | None:
    """An indented 'key: value' export (YAML-like) as nested dicts and lists, or None when any line is not that shape.
    Values stay strings; the mapping reader parses them like CSV cells."""
    lines = [ln.rstrip() for ln in text.split("\n") if ln.strip() and not ln.lstrip().startswith("#")]
    if (
        len(lines) < 4
        or not all(_OUTLINE_LINE.match(ln) and "  " not in ln.strip() for ln in lines)
        or not any(ln.startswith(" ") for ln in lines)
    ):
        return None

    def indent(i: int) -> int:
        return len(lines[i]) - len(lines[i].lstrip(" "))

    def block(i: int, depth: int) -> tuple[Any, int]:
        if lines[i].lstrip().startswith("- "):
            items: list = []
            while i < len(lines) and indent(i) == depth and lines[i].lstrip().startswith("- "):
                rest = lines[i].lstrip()[2:].lstrip()
                if re.match(r"[A-Za-z_][\w ]*:( |$)", rest):
                    lines[i] = " " * (depth + 2) + rest
                    item, i = block(i, depth + 2)
                else:
                    item, i = rest.strip("'\""), i + 1
                items.append(item)
            return items, i
        mapping: dict = {}
        while i < len(lines) and indent(i) == depth and not lines[i].lstrip().startswith("- "):
            key, _, value = lines[i].strip().partition(":")
            i += 1
            if value.strip():
                mapping[key.strip()] = value.strip().strip("'\"")
            elif i < len(lines) and (indent(i) > depth or (indent(i) == depth and lines[i].lstrip().startswith("- "))):
                mapping[key.strip()], i = block(i, indent(i))
            else:
                mapping[key.strip()] = None
        return mapping, i

    data, end = block(0, indent(0))
    return data if end == len(lines) and isinstance(data, dict) else None


def _looks_like_csv(text: str) -> bool:
    lines = [ln for ln in text.splitlines() if ln.strip()][:12]
    if len(lines) < 3:
        return False
    for sep in (",", ";"):
        counts = [ln.count(sep) for ln in lines]
        if (
            min(counts) >= 1
            and sum(c == counts[-1] for c in counts) >= len(lines) - 2
            and not any("  " in ln for ln in lines)
        ):
            return True
    return False


def _email_body(raw: bytes) -> str:
    """The text of an email: its plain-text part (or HTML part made plain), with the From and Subject headers kept
    on top so the vendor and invoice number they carry can still be read."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    part = msg.get_body(preferencelist=("plain", "html"))
    body = part.get_content() if part is not None else ""
    if part is not None and part.get_content_type() == "text/html":
        body = _html_to_text(body)
    headers = [f"{h}: {msg[h]}" for h in ("From", "Subject", "Date") if msg[h]]
    return "\n".join(headers) + "\n\n" + body.replace("\r\n", "\n")


def _pdf_text(raw: bytes) -> str:
    import pypdf

    # pypdf logs what it repairs ("EOF marker not found"); a PDF it cannot read raises, and that becomes the reason
    logging.getLogger("pypdf").setLevel(logging.ERROR)

    try:
        reader = pypdf.PdfReader(io.BytesIO(raw))
        if reader.is_encrypted and not reader.decrypt(""):
            raise UnreadableDocument("PDF is password-protected")
        text = "\f".join(page.extract_text() or "" for page in reader.pages)
    except UnreadableDocument:
        raise
    except Exception as e:  # pypdf raises many types for corrupt files
        if "decrypt" in str(e).lower() or "password" in str(e).lower():
            raise UnreadableDocument("PDF is password-protected") from e
        raise UnreadableDocument(f"PDF could not be parsed: {e}") from e
    if not text.replace("\f", "").strip():
        raise UnreadableDocument("PDF has no text layer (a scanned image; there is no OCR offline)")
    return text


def _html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", s)
    s = re.sub(r"(?i)</tr\s*>|<br\s*/?>|</p\s*>|</h\d\s*>|</div\s*>|</li\s*>|</title\s*>|</table\s*>", "\n", s)
    s = re.sub(r"(?i)<t[dh]\b[^>]*>", "\t", s)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s)
