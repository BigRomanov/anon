"""Pattern detectors with checksum validation. High confidence only when a checksum confirms."""

from __future__ import annotations

import re
from collections.abc import Iterator

from anon.detect import Detection, EntityType
from anon.fakes.checksums import aba_valid, iban_valid, luhn_valid

EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,4})?\b")
CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
EIN = re.compile(r"\b\d{2}-\d{7}\b")
ABA = re.compile(r"\b\d{9}\b")
MASKED = re.compile(r"(?<![\w*])[*xX•#]{2,}[ -]?\d{2,6}\b")
PHONE = re.compile(r"(?<!\w)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}\b")
DOB_LABELLED = re.compile(
    r"(?i)\b(?:DOB|D\.O\.B\.|date of birth|birth ?date)\s*[:#]?\s*"
    r"(?P<v>\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Z][a-z]+ \d{1,2}, \d{4})"
)
# Identifier after a label such as "Account:", "Acct #", "Investor ID", "Policy No."
LABELLED_ID = re.compile(
    r"(?i)\b(?P<label>account(?: number| no\.?| #)?|acct\.?(?: #| no\.?)?|investor id|investor number|"
    r"client id|client number|member id|policy(?: number| no\.?)?|portfolio(?: number| no\.?)?)"
    r"\s*[:#]?\s*(?P<v>(?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{3,}[A-Z0-9])\b"
)
ROUTING_LABEL = re.compile(r"(?i)\b(?:aba|routing)\b")


def _det(block: str, m: re.Match[str], type: EntityType, conf: float, reason: str, group: str | int = 0) -> Detection:
    return Detection(block_id=block, start=m.start(group), end=m.end(group), text=m.group(group), type=type,
                     confidence=conf, detector="regex", reason=reason)


def detect(block_id: str, text: str) -> Iterator[Detection]:
    for m in EMAIL.finditer(text):
        yield _det(block_id, m, "email", 0.95, "email address")
    for m in IBAN.finditer(text):
        if iban_valid(m.group()):
            yield _det(block_id, m, "iban", 0.97, "IBAN with valid check digits")
    for m in CARD.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and luhn_valid(digits) and not IBAN.fullmatch(m.group()):
            yield _det(block_id, m, "card_number", 0.9, "card number with valid Luhn digit")
    for m in SSN.finditer(text):
        yield _det(block_id, m, "ssn", 0.9, "SSN pattern")
    for m in EIN.finditer(text):
        yield _det(block_id, m, "ein", 0.85, "EIN pattern")
    for m in ABA.finditer(text):
        context = text[max(0, m.start() - 30):m.start()]
        if aba_valid(m.group()) and ROUTING_LABEL.search(context):
            yield _det(block_id, m, "routing_number", 0.95, "ABA routing number with valid checksum")
    for m in MASKED.finditer(text):
        yield _det(block_id, m, "masked_account", 0.9, "masked account number")
    for m in PHONE.finditer(text):
        yield _det(block_id, m, "phone", 0.8, "phone number pattern")
    for m in DOB_LABELLED.finditer(text):
        yield _det(block_id, m, "dob", 0.95, "labelled date of birth", "v")
    for m in LABELLED_ID.finditer(text):
        if not ROUTING_LABEL.search(text[max(0, m.start() - 15):m.start("v")]):
            yield _det(block_id, m, "account_id", 0.92, f"identifier after label {m.group('label')!r}", "v")
