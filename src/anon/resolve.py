"""Normalization and entity resolution: different surface forms of one thing map to one entity."""

from __future__ import annotations

import re

from anon.detect import ID_TYPES, Detection

HONORIFICS = {"mr", "mrs", "ms", "miss", "dr", "prof", "sir", "jr", "sr", "ii", "iii", "iv", "esq"}


def normalize(type: str, surface: str) -> str:
    s = surface.strip()
    if type in ID_TYPES or type == "masked_account":
        return re.sub(r"[^A-Za-z0-9*]", "", s).upper()
    if type == "email":
        return s.lower()
    if type == "person":
        if "," in s:
            last, _, first = s.partition(",")
            s = f"{first} {last}"
        words = [w for w in re.split(r"[\s.]+", s.lower()) if w and w not in HONORIFICS]
        return " ".join(words)
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s&]", "", s.lower())).strip()


def masked_tail(surface: str) -> str:
    return "".join(c for c in surface if c.isdigit())


class Resolver:
    """Links detections to vault entities, creating entities and aliases as needed."""

    def __init__(self, vault) -> None:
        self.vault = vault

    def resolve(self, det: Detection, doc_id: str) -> str:
        type = det.type
        if type == "masked_account":
            linked = self._link_masked(det.text)
            if linked:
                self.vault.add_alias(linked, det.text, normalize(type, det.text), doc_id)
                return linked
        norm = normalize(type, det.text)
        compatible = {type} | ({"account_id", "iban", "card_number"} if type in {"account_id", "iban"} else set())
        for entity in self.vault.find_entities_by_normalized(norm):
            if entity.type in compatible:
                self.vault.add_alias(entity.id, det.text, norm, doc_id)
                return entity.id
        entity = self.vault.add_entity(type, role=det.role, is_public=det.is_public)
        self.vault.add_alias(entity.id, det.text, norm, doc_id)
        if type == "account_id":
            self._adopt_masked(entity.id, norm)
        return entity.id

    def _adopt_masked(self, account_id: str, norm: str) -> None:
        """A masked form seen before its full account number: merge it into the account now."""
        aliases = self.vault.private_aliases_with_types()
        for eid, etype, surface, _ in aliases:
            tail = masked_tail(surface)
            if etype != "masked_account" or len(tail) < 3 or not norm.endswith(tail):
                continue
            candidates = {a for a, t, _, n in aliases if t == "account_id" and n.endswith(tail)}
            if candidates == {account_id}:
                self.vault.merge_entities(eid, account_id)

    def _link_masked(self, surface: str) -> str | None:
        tail = masked_tail(surface)
        if len(tail) < 3:
            return None
        matches = {eid for eid, etype, _surface, norm in self.vault.private_aliases_with_types()
                   if etype == "account_id" and norm.endswith(tail.upper())}
        return matches.pop() if len(matches) == 1 else None
