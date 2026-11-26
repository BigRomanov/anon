"""LLM span classification through the OpenAI API (Zero Data Retention project, ``store=False``).

The model gets one block of extracted text (never file bytes or images) plus the client's known
entities, and returns the exact substrings it considers names, entities, addresses or identifiers,
with role and public/private flag. Offsets are found locally by searching for those substrings.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from anon.detect import Detection, EntityType

DEFAULT_MODEL = "gpt-5"
MAX_BLOCK_CHARS = 12_000

INSTRUCTIONS = """\
You classify text extracted from a financial document so it can be anonymized.

Return every substring that identifies a PRIVATE party or their accounts:
- individual investors, beneficiaries, signers on the investor side (type "person")
- private investing entities such as family trusts, personal holding LLCs, foundations (type "investing_entity")
- private home or mailing addresses of those parties (type "address"); include the street line and the city/state/zip line
- account numbers, investor IDs, IBANs, tax IDs, emails, phone numbers, dates of birth

Also return PUBLIC organizations and their staff, with is_public = true, so they are kept unchanged:
funds, general partners, managers, administrators, custodians, banks, issuers, and their employees.

Do NOT return investment names, tickers, amounts, percentages or ordinary dates.
Copy each substring exactly as it appears in the text. Give a confidence between 0 and 1.
"""


class LlmFinding(BaseModel):
    text: str = Field(description="Exact substring from the input text")
    type: Literal["person", "investing_entity", "organization", "address", "account_id", "iban",
                  "ssn", "ein", "email", "phone", "dob"]
    role: str | None = Field(description="investor, beneficiary, public_staff, fund, gp, administrator, bank, ...")
    is_public: bool
    confidence: float
    reason: str


class LlmFindings(BaseModel):
    findings: list[LlmFinding]


class Classifier(Protocol):
    def classify(self, label: str, text: str, known_private: list[str], known_public: list[str]) -> list[LlmFinding]:
        ...


def build_prompt(label: str, text: str, known_private: list[str], known_public: list[str]) -> str:
    return json.dumps({
        "block": label,
        "known_private_entities": known_private[:200],
        "known_public_entities": known_public[:200],
        "text": text,
    }, ensure_ascii=False)


class OpenAIClassifier:
    def __init__(self, cache_dir: Path, model: str | None = None, client: object | None = None) -> None:
        self.model = model or os.environ.get("ANON_OPENAI_MODEL", DEFAULT_MODEL)
        self.cache_dir = cache_dir
        self._client = client

    @property
    def client(self):
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI()
        return self._client

    def classify(self, label: str, text: str, known_private: list[str], known_public: list[str]) -> list[LlmFinding]:
        findings: list[LlmFinding] = []
        for chunk in _chunks(text):
            prompt = build_prompt(label, chunk, known_private, known_public)
            key = hashlib.sha256(f"{self.model}\x1f{INSTRUCTIONS}\x1f{prompt}".encode()).hexdigest()
            cached = self.cache_dir / f"{key}.json"
            if cached.exists():
                result = LlmFindings.model_validate_json(cached.read_text())
            else:
                response = self.client.responses.parse(
                    model=self.model,
                    instructions=INSTRUCTIONS,
                    input=prompt,
                    text_format=LlmFindings,
                    store=False,
                )
                result = response.output_parsed or LlmFindings(findings=[])
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                cached.write_text(result.model_dump_json())
            findings.extend(result.findings)
        return findings


def _chunks(text: str) -> Iterator[str]:
    if len(text) <= MAX_BLOCK_CHARS:
        yield text
        return
    current: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        if size + len(line) > MAX_BLOCK_CHARS and current:
            yield "".join(current)
            current, size = [], 0
        current.append(line)
        size += len(line)
    if current:
        yield "".join(current)


def _occurrences(text: str, needle: str) -> Iterator[int]:
    start = text.find(needle)
    while start != -1:
        yield start
        start = text.find(needle, start + 1)


def to_detections(block_id: str, text: str, findings: list[LlmFinding]) -> Iterator[Detection]:
    for f in findings:
        needle = f.text.strip()
        if len(needle) < 2:
            continue
        positions = list(_occurrences(text, needle))
        if not positions:
            lowered = text.lower()
            positions = list(_occurrences(lowered, needle.lower()))
        type: EntityType = f.type
        for pos in positions:
            yield Detection(block_id=block_id, start=pos, end=pos + len(needle), text=text[pos:pos + len(needle)],
                            type=type, role=f.role, is_public=f.is_public,
                            confidence=max(0.0, min(1.0, f.confidence)), detector="llm", reason=f.reason)
