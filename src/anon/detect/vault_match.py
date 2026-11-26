"""Find every known alias of this client's private entities, so returning values are always caught."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator

from anon.detect import ID_TYPES, Detection

MIN_ID_DIGITS = 6


def _alias_pattern(surface: str, normalized: str, type: str) -> re.Pattern[str]:
    if type in ID_TYPES and normalized.isalnum() and sum(c.isdigit() for c in normalized) >= MIN_ID_DIGITS:
        # Same characters with any (or no) separators between them.
        body = r"[ .\-/]?".join(re.escape(c) for c in normalized)
        return re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.IGNORECASE)
    return re.compile(rf"(?<!\w){re.escape(surface)}(?!\w)", re.IGNORECASE)


class VaultMatcher:
    def __init__(self, aliases: Iterable[tuple[str, str, str, str]]) -> None:
        """``aliases``: (entity_id, entity_type, surface, normalized) of private entities."""
        self._patterns = [
            (eid, etype, _alias_pattern(surface, normalized, etype))
            for eid, etype, surface, normalized in aliases
            if len(surface) >= 3
        ]

    def detect(self, block_id: str, text: str) -> Iterator[Detection]:
        for eid, etype, pattern in self._patterns:
            for m in pattern.finditer(text):
                yield Detection(block_id=block_id, start=m.start(), end=m.end(), text=m.group(), type=etype,
                                confidence=0.99, detector="vault", reason=f"known alias of {eid}")
