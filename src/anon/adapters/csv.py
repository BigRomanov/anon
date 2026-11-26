"""CSV adapter and rewriter: byte-exact, so every unchanged byte of the file stays identical."""

from __future__ import annotations

import csv as _csv
from dataclasses import dataclass
from pathlib import Path

from anon.ir import Block, CsvLoc, DocumentIR, Span

ENCODINGS = ("utf-8-sig", "utf-8", "cp1252")


@dataclass
class CsvFormat:
    encoding: str
    delimiter: str
    quotechar: str


def detect_format(raw: bytes) -> CsvFormat:
    for encoding in ENCODINGS:
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 decodes almost anything
        raise ValueError("Unknown CSV encoding")
    try:
        dialect = _csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
        delimiter, quotechar = dialect.delimiter, dialect.quotechar or '"'
    except _csv.Error:
        delimiter, quotechar = ",", '"'
    return CsvFormat(encoding, delimiter, quotechar)


@dataclass
class Field:
    row: int
    col: int
    value: str
    start: int   # character offsets of the raw field in the decoded text
    end: int
    quoted: bool


def parse_fields(text: str, delimiter: str, quotechar: str) -> list[Field]:
    """RFC 4180-style parser that keeps the character range of every raw field."""
    fields: list[Field] = []
    i, n, row, col = 0, len(text), 0, 0
    while i <= n:
        start = i
        if i < n and text[i] == quotechar:
            i += 1
            value = []
            while i < n:
                if text[i] == quotechar:
                    if i + 1 < n and text[i + 1] == quotechar:
                        value.append(quotechar)
                        i += 2
                        continue
                    i += 1
                    break
                value.append(text[i])
                i += 1
            fields.append(Field(row, col, "".join(value), start, i, True))
        else:
            while i < n and text[i] not in (delimiter, "\r", "\n"):
                i += 1
            if not (i == n and start == n and col == 0):
                fields.append(Field(row, col, text[start:i], start, i, False))
        if i >= n:
            break
        if text[i] == delimiter:
            col += 1
            i += 1
        else:
            i += 2 if text.startswith("\r\n", i) else 1
            row, col = row + 1, 0
            if i == n:
                break
    return fields


def _bom_len(raw: bytes) -> int:
    return 3 if raw.startswith(b"\xef\xbb\xbf") else 0


def extract(path: Path, doc_id: str) -> DocumentIR:
    raw = path.read_bytes()
    fmt = detect_format(raw)
    text = raw.decode(fmt.encoding)
    fields = parse_fields(text, fmt.delimiter, fmt.quotechar)
    headers = {f.col: f.value for f in fields if f.row == 0}
    codec = "utf-8" if fmt.encoding == "utf-8-sig" else fmt.encoding
    offset = _bom_len(raw)

    spans, prev_end, byte_pos = [], 0, offset
    for f in fields:
        byte_pos += len(text[prev_end:f.start].encode(codec))
        byte_len = len(text[f.start:f.end].encode(codec))
        prev_end = f.end
        if f.value:
            spans.append(Span(
                id=f"r{f.row}c{f.col}",
                text=f.value,
                loc=CsvLoc(row=f.row, col=f.col, byte_start=byte_pos, byte_end=byte_pos + byte_len, quoted=f.quoted),
                column_header=headers.get(f.col) if f.row > 0 else None,
                sep_before="\n" if f.col == 0 else " | ",
            ))
        byte_pos += byte_len
    block = Block(id="table", label="csv table", span_ids=[s.id for s in spans])
    return DocumentIR(doc_id=doc_id, format="csv", file_name=path.name, spans=spans, blocks=[block])


def _quote(value: str, fmt: CsvFormat, was_quoted: bool) -> str:
    needs = was_quoted or any(c in value for c in (fmt.delimiter, fmt.quotechar, "\r", "\n"))
    if not needs:
        return value
    return fmt.quotechar + value.replace(fmt.quotechar, fmt.quotechar * 2) + fmt.quotechar


def rewrite(src: Path, dst: Path, new_values: dict[str, tuple[CsvLoc, str]]) -> None:
    """Write ``src`` to ``dst`` with each field in ``new_values`` (span id -> (loc, value)) replaced."""
    raw = src.read_bytes()
    fmt = detect_format(raw)
    codec = "utf-8" if fmt.encoding == "utf-8-sig" else fmt.encoding
    out, pos = bytearray(), 0
    for loc, value in sorted(new_values.values(), key=lambda lv: lv[0].byte_start):
        out += raw[pos:loc.byte_start]
        out += _quote(value, fmt, loc.quoted).encode(codec)
        pos = loc.byte_end
    out += raw[pos:]
    dst.write_bytes(bytes(out))
