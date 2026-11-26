"""Detectors and the detection model shared by all of them."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

EntityType = Literal[
    "person", "investing_entity", "organization", "account_id", "masked_account", "iban", "card_number",
    "routing_number", "ssn", "ein", "address", "email", "phone", "dob", "signature",
]
ID_TYPES = frozenset({"account_id", "iban", "card_number", "routing_number", "ssn", "ein", "phone"})


class Detection(BaseModel):
    """A detected value: character offsets ``[start, end)`` inside one block's joined text."""

    block_id: str
    start: int
    end: int
    text: str
    type: EntityType
    role: str | None = None
    is_public: bool = False
    confidence: float
    detector: str
    reason: str = ""

    def overlaps(self, other: Detection) -> bool:
        return self.block_id == other.block_id and self.start < other.end and other.start < self.end
