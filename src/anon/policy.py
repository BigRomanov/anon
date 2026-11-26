"""Policy: what to do with each detection (replace, keep, remove) and whether a human must look."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from anon.detect import Detection

Action = Literal["replace", "keep", "remove", "review"]

DEFAULT_CATEGORIES: dict[str, Action] = {
    "person.investor": "replace",
    "person.public_staff": "keep",
    "entity.investing_private": "replace",
    "account_number": "replace",
    "tax_id": "replace",
    "routing_number": "keep",
    "address.private": "replace",
    "contact.private": "replace",
    "dob": "replace",
    "signature": "remove",
    "entity.public": "keep",
    "investment": "keep",
    "amount": "keep",
    "date": "keep",
}
DEFAULT_THRESHOLDS = {"auto_accept": 0.90, "review_below": 0.90, "ignore_below": 0.20}

TYPE_CATEGORY = {
    "investing_entity": "entity.investing_private",
    "organization": "entity.public",
    "account_id": "account_number",
    "masked_account": "account_number",
    "iban": "account_number",
    "card_number": "account_number",
    "routing_number": "routing_number",
    "ssn": "tax_id",
    "ein": "tax_id",
    "address": "address.private",
    "email": "contact.private",
    "phone": "contact.private",
    "dob": "dob",
    "signature": "signature",
}


@dataclass(frozen=True)
class Decision:
    action: Action          # replace | keep | remove
    status: str             # auto | pending | ignored


@dataclass
class Policy:
    categories: dict[str, Action]
    thresholds: dict[str, float]

    @classmethod
    def load(cls, path: Path | None) -> Policy:
        categories, thresholds = dict(DEFAULT_CATEGORIES), dict(DEFAULT_THRESHOLDS)
        if path is not None and path.exists():
            data = yaml.safe_load(path.read_text()) or {}
            categories.update(data.get("categories") or {})
            thresholds.update(data.get("thresholds") or {})
        return cls(categories, thresholds)

    def category(self, det: Detection) -> str:
        if det.is_public:
            return "entity.public"
        if det.type == "person":
            return "person.public_staff" if det.role == "public_staff" else "person.investor"
        return TYPE_CATEGORY[det.type]

    def decide(self, det: Detection) -> Decision:
        action = self.categories.get(self.category(det), "review")
        if det.confidence < self.thresholds["ignore_below"]:
            return Decision("keep", "ignored")
        if action == "keep":
            # Keeping a value never leaks anything new, but a low-confidence "public" reading of
            # something that might be private deserves a look.
            return Decision("keep", "pending" if det.is_public and det.confidence < self.thresholds["review_below"]
                            else "auto")
        if action == "review":
            return Decision("replace", "pending")
        if det.type == "signature" or det.confidence < self.thresholds["auto_accept"]:
            return Decision(action, "pending")
        return Decision(action, "auto")
