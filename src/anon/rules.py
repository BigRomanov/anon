"""Reviewer rules and the global public-entity list.

A rule turns a review decision into something detection applies on its own (detector layer 3):

- ``public``: the text is a public name or detail; keep it, never send it to review again.
- ``private``: the text is private data of the given type; replace it wherever it appears.
- ``allow``: the text is not sensitive here (e.g. "Purchase Price" when Price is an investor's
  surname); drop detections inside it and let the re-detection gate ignore it.

Client rules live in the client vault. The global list holds only ``public`` rules, so it never contains
private data and can be shared by all clients on the machine.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from anon import workspace
from anon.detect import Detection

PATTERN_KINDS = ("exact", "normalized", "regex")
ACTIONS = ("public", "private", "allow")
GLOBAL_TYPES = ("organization", "person", "investing_entity", "address")


class RuleError(Exception):
    pass


@dataclass(frozen=True)
class Rule:
    pattern: str
    pattern_kind: str = "exact"
    action: str = "public"
    entity_type: str | None = None
    role: str | None = None
    scope: str = "client"
    id: int | None = None

    def compile(self) -> re.Pattern[str]:
        return compile_pattern(self.pattern, self.pattern_kind)

    @property
    def label(self) -> str:
        return f"{self.scope} rule {self.id}" if self.id is not None else f"{self.scope} rule"


def compile_pattern(pattern: str, kind: str) -> re.Pattern[str]:
    if kind == "exact":
        return re.compile(rf"(?<!\w){re.escape(pattern)}(?!\w)", re.IGNORECASE)
    if kind == "normalized":
        words = re.findall(r"\w+", pattern)
        if not words:
            raise RuleError("A normalized pattern needs at least one word.")
        return re.compile(r"(?<!\w)" + r"[\W_]+".join(re.escape(w) for w in words) + r"(?!\w)", re.IGNORECASE)
    if kind == "regex":
        try:
            return re.compile(pattern)
        except re.error as exc:
            raise RuleError(f"Invalid regex: {exc}") from exc
    raise RuleError(f"Unknown pattern kind {kind!r}; use one of {', '.join(PATTERN_KINDS)}.")


def validate(rule: Rule) -> None:
    if rule.action not in ACTIONS:
        raise RuleError(f"Unknown action {rule.action!r}; use one of {', '.join(ACTIONS)}.")
    if len(rule.pattern.strip()) < 3:
        raise RuleError("Patterns must be at least 3 characters long.")
    if rule.action == "private" and not rule.entity_type:
        raise RuleError("A private rule needs an entity type.")
    if rule.scope == "global" and rule.action != "public":
        raise RuleError("Global rules may only mark things public; private rules stay with the client.")
    if rule.scope == "global" and (rule.entity_type or "organization") not in GLOBAL_TYPES:
        raise RuleError(f"Global rules are limited to {', '.join(GLOBAL_TYPES)}.")
    pattern = rule.compile()
    if pattern.search("") is not None:
        raise RuleError("Pattern matches empty text.")


def from_vault(rows: Iterable[dict]) -> list[Rule]:
    return [Rule(r["pattern"], r["pattern_kind"], r["action"], r["entity_type"], r["role"], "client", r["id"])
            for r in rows]


# -- global public-entity list ------------------------------------------------------------------


def global_path() -> Path:
    return workspace.data_root() / "global" / "public_entities.json"


def load_global() -> list[Rule]:
    path = global_path()
    if not path.exists():
        return []
    entries = json.loads(path.read_text())
    return [Rule(e["pattern"], e.get("pattern_kind", "exact"), "public", e.get("entity_type"), e.get("role"),
                 "global", i) for i, e in enumerate(entries)]


def _save_global(rules: list[Rule]) -> None:
    workspace.ensure_data_root()
    path = global_path()
    path.parent.mkdir(exist_ok=True)
    entries = [{k: v for k, v in asdict(r).items() if k in ("pattern", "pattern_kind", "entity_type", "role")}
               | {"added_at": datetime.now(UTC).date().isoformat()} for r in rules]
    path.write_text(json.dumps(entries, indent=1, sort_keys=True))


def add_global(pattern: str, entity_type: str = "organization", role: str | None = None,
               pattern_kind: str = "exact") -> Rule:
    rule = Rule(pattern.strip(), pattern_kind, "public", entity_type, role, "global")
    validate(rule)
    existing = load_global()
    if any(r.pattern.lower() == rule.pattern.lower() and r.pattern_kind == pattern_kind for r in existing):
        return next(r for r in existing if r.pattern.lower() == rule.pattern.lower())
    _save_global([*existing, rule])
    return rule


def remove_global(pattern: str) -> None:
    existing = load_global()
    kept = [r for r in existing if r.pattern.lower() != pattern.strip().lower()]
    if len(kept) == len(existing):
        raise RuleError(f"{pattern!r} is not on the global public list.")
    _save_global(kept)


# -- matching -----------------------------------------------------------------------------------


class RuleMatcher:
    def __init__(self, rules: Iterable[Rule]) -> None:
        self.rules = [(r, r.compile()) for r in rules]

    def detect(self, block_id: str, text: str) -> Iterator[Detection]:
        """Detections for ``public`` and ``private`` rules."""
        for rule, pattern in self.rules:
            if rule.action == "allow":
                continue
            for m in pattern.finditer(text):
                if not m.group().strip():
                    continue
                public = rule.action == "public"
                yield Detection(block_id=block_id, start=m.start(), end=m.end(), text=m.group(),
                                type=rule.entity_type or ("organization" if public else "person"),  # type: ignore[arg-type]
                                role=rule.role, is_public=public, confidence=0.99, detector="rule",
                                reason=f"{rule.label}: {rule.action}")

    def allowed(self, block_id: str, text: str) -> list[tuple[int, int]]:
        return [(m.start(), m.end()) for rule, pattern in self.rules if rule.action == "allow"
                for m in pattern.finditer(text) if m.group()]

    def allowed_phrases(self, text: str) -> list[str]:
        return sorted({m.group() for rule, pattern in self.rules if rule.action == "allow"
                       for m in pattern.finditer(text) if m.group()}, key=len, reverse=True)

    def public_phrases(self, text: str) -> list[str]:
        return sorted({m.group() for rule, pattern in self.rules if rule.action == "public"
                       for m in pattern.finditer(text) if m.group()}, key=len, reverse=True)


def drop_allowed(detections: list[Detection], allowed: dict[str, list[tuple[int, int]]]) -> list[Detection]:
    """Remove detections inside allowed text, except known private values (vault matches)."""
    def inside(d: Detection) -> bool:
        return any(a <= d.start and d.end <= b for a, b in allowed.get(d.block_id, []))
    return [d for d in detections if d.detector == "vault" or not inside(d)]
