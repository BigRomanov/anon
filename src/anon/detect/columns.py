"""Column-level classification for tabular formats, from the column header.

A column whose header says "Account number" is an account column: every non-empty cell in it is an
account id, without asking the LLM about each cell.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

from anon.detect import Detection, EntityType
from anon.ir import DocumentIR

# (header pattern, type, role); first match wins.
HEADER_RULES: list[tuple[re.Pattern[str], EntityType, str | None]] = [
    (re.compile(r"(?i)\b(ssn|social security)\b"), "ssn", None),
    (re.compile(r"(?i)\b(ein|tax ?id|tin)\b"), "ein", None),
    (re.compile(r"(?i)\biban\b"), "iban", None),
    (re.compile(r"(?i)\b(routing|aba)\b"), "routing_number", None),
    (re.compile(r"(?i)\b(account|acct|investor id|client id|portfolio (no|number|id))\b"), "account_id", None),
    (re.compile(r"(?i)\b(e-?mail)\b"), "email", None),
    (re.compile(r"(?i)\b(phone|mobile|tel)\b"), "phone", None),
    (re.compile(r"(?i)\b(date of birth|dob|birth ?date)\b"), "dob", None),
    (re.compile(r"(?i)\b(address|street)\b"), "address", None),
    (re.compile(r"(?i)\b(investing entity|entity name|trust|holding entity|legal entity)\b"), "investing_entity", "investor"),
    (re.compile(r"(?i)\b(investor|client|holder|owner|beneficiary|account name|name)\b"), "person", "investor"),
]
PUBLIC_HEADERS = re.compile(r"(?i)\b(fund|security|investment|issuer|manager|gp|custodian|administrator|ticker|isin|cusip)\b")


def classify_header(header: str) -> tuple[EntityType, str | None] | None:
    if PUBLIC_HEADERS.search(header) and not re.search(r"(?i)\b(account|acct|investor id)\b", header):
        return None
    for pattern, type, role in HEADER_RULES:
        if pattern.search(header):
            return type, role
    return None


def detect(ir: DocumentIR) -> Iterator[Detection]:
    for block in ir.blocks:
        _, offsets = ir.block_text(block)
        for start, end, sid in offsets:
            span = ir.span(sid)
            if not span.column_header or not span.text.strip():
                continue
            verdict = classify_header(span.column_header)
            if verdict is None:
                continue
            type, role = verdict
            yield Detection(block_id=block.id, start=start, end=end, text=span.text, type=type, role=role,
                            confidence=0.9, detector="column", reason=f"column {span.column_header!r}")
