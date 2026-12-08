"""Generate each entity's fake once, then render it into every surface form it appears in.

Rendering keeps the surface's layout and case. In PDFs a fake must also be drawable with the glyphs
of the embedded font at every occurrence, so generation filters candidates by those glyph sets.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from typing import Any

from faker import Faker

from anon.fakes.identifiers import (
    MAX_ATTEMPTS,
    FakeGenerationError,
    fake_aba_routing,
    fake_account_number,
    fake_card_number,
    fake_date_of_birth,
    fake_ein,
    fake_iban,
    fake_ssn,
    randomize_pattern,
    render_masked,
)
from anon.fakes.names import GIVEN, INITIAL, PUBLIC_EMAIL_DOMAINS, SURNAME, NameMapper, match_case
from anon.fakes.seed import derive_rng
from anon.resolve import normalize

# One entry per occurrence: the characters its font can draw (with their widths, 1/1000 em, when known),
# or None when any character will do (spreadsheets, CSV).
GlyphSets = list[Mapping[str, float] | frozenset[str] | None]
ADDRESS_POOL = 25

ENTITY_GENERIC_WORDS = {
    "family", "trust", "revocable", "irrevocable", "living", "dynasty", "llc", "l.l.c.", "lp", "l.p.", "llp",
    "inc", "inc.", "ltd", "ltd.", "limited", "holdings", "holding", "partners", "partnership", "foundation",
    "investments", "investment", "capital", "group", "company", "co", "co.", "corp", "corp.", "of", "the",
    "and", "&", "u/a", "dtd", "dated", "fbo", "ira", "roth", "sep", "trustee", "trustees", "estate", "office",
}
DATE_FORMATS = ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d", "%d.%m.%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y")
MASKED_SURFACE = re.compile(r"[*xX•#]{2,}")
CITY_LINE = re.compile(r",\s*[A-Z]{2}\s+\d{5}(-\d{4})?\s*$")


class RenderError(Exception):
    pass


def text_width(text: str, font: Mapping[str, float]) -> float:
    default = sum(font.values()) / len(font) if font else 500.0
    return sum(font.get(ch, font.get(" ", default) if ch.isspace() else default) for ch in text)


def width_score(original: str, glyphsets: GlyphSets) -> Callable[[str], float] | None:
    """Worst relative width difference over every font the value is drawn in (design 6.4)."""
    fonts = [g for g in glyphsets if isinstance(g, Mapping) and g]
    if not fonts:
        return None
    unique = list({tuple(sorted(f.items())): f for f in fonts}.values())
    targets = [(f, text_width(original, f) or 1.0) for f in unique]
    return lambda candidate: max(abs(text_width(candidate, f) - t) / t for f, t in targets)


def fits(text: str, glyphsets: Iterable[Mapping[str, float] | frozenset[str] | None]) -> bool:
    return all(g is None or all(ch in g or ch.isspace() and " " in g for ch in text) for g in glyphsets)


def reapply_layout(template: str, compact: str) -> str:
    if sum(c.isalnum() for c in template) != len(compact):
        return compact
    it = iter(compact)
    return "".join(next(it) if c.isalnum() else c for c in template)


def _words(surface: str) -> list[tuple[str, bool]]:
    """Split into (piece, is_word) keeping separators."""
    return [(p, bool(re.fullmatch(r"[A-Za-z][A-Za-z'’]*", p))) for p in re.split(r"([A-Za-z][A-Za-z'’]*)", surface) if p]


class FakeFactory:
    def __init__(self, vault, secret: bytes, locale: str = "en_US") -> None:
        self.vault = vault
        self.secret = secret
        self.names = NameMapper(vault, secret, locale)
        self.locale = locale

    # -- token helpers ---------------------------------------------------------------------------

    def _token_accept(self, templates: list[tuple[str, Any]]) -> Callable[[str], bool]:
        return lambda cand: all(fits(match_case(t, cand), [g]) for t, g in templates)

    def _token_score(self, word: str, glyphsets: GlyphSets) -> Callable[[str], float] | None:
        score = width_score(word, glyphsets)
        return None if score is None else (lambda cand: score(match_case(word, cand)))

    def _person_tokens(self, surface: str) -> list[tuple[str, str]]:
        """(word, kind) for each name word of a person surface."""
        s = surface
        reversed_order = "," in s
        words = [w for w, is_word in _words(s) if is_word and w.lower().strip(".") not in
                 {"mr", "mrs", "ms", "dr", "jr", "sr", "ii", "iii", "iv", "esq"}]
        if not words:
            return []
        out = []
        surname_index = 0 if reversed_order else len(words) - 1
        for i, w in enumerate(words):
            if len(w) == 1:
                out.append((w, INITIAL))
            else:
                out.append((w, SURNAME if i == surname_index else GIVEN))
        return out

    def _entity_tokens(self, surface: str) -> list[tuple[str, str]]:
        out = []
        for w, is_word in _words(surface):
            if not is_word or w.lower() in ENTITY_GENERIC_WORDS:
                continue
            if w.isupper() and len(w) <= 3:
                out += [(ch, INITIAL) for ch in w]
            elif self.vault.get_token(GIVEN, w.lower()) is not None:
                out.append((w, GIVEN))
            else:
                out.append((w, SURNAME))
        return out

    def _map_tokens(self, tokens: list[tuple[str, str]], glyphsets: GlyphSets) -> dict[tuple[str, str], str]:
        mapping = {}
        for word, kind in tokens:
            accept = self._token_accept([(word, g) for g in glyphsets])
            score = self._token_score(word, glyphsets) if kind != INITIAL else None
            mapping[(word, kind)] = self.names.map_token(kind, word, accept, score)
        return mapping

    def _render_tokens(self, surface: str, tokens: list[tuple[str, str]], glyphsets: GlyphSets) -> str:
        mapping = self._map_tokens(tokens, glyphsets)
        by_word = {}
        for (word, kind), fake in mapping.items():
            by_word.setdefault(word, fake)
        out = []
        for piece, is_word in _words(surface):
            if is_word and piece in by_word:
                out.append(by_word[piece])
            elif is_word and piece.isupper() and len(piece) <= 3 and all((c, INITIAL) in mapping for c in piece):
                out.append("".join(mapping[(c, INITIAL)] for c in piece))
            else:
                out.append(piece)
        return "".join(out)

    # -- public API ------------------------------------------------------------------------------

    def render(self, entity_id: str, type: str, surface: str, glyphsets: GlyphSets,
               linked_fake: str | None = None) -> str:
        """Fake text for ``surface``; ``glyphsets`` covers every known occurrence of the entity."""
        if type == "person":
            result = self._render_tokens(surface, self._person_tokens(surface), glyphsets)
        elif type == "investing_entity":
            result = self._render_tokens(surface, self._entity_tokens(surface), glyphsets)
        elif type == "email":
            result = self._render_email(surface, glyphsets)
        elif type == "masked_account":
            base = linked_fake or self._ensure_id(entity_id, "account_id", surface, glyphsets)
            result = render_masked(surface, base)
        elif type == "address":
            result = self._render_address(entity_id, surface, glyphsets)
        elif type == "dob":
            result = self._render_dob(surface)
        elif MASKED_SURFACE.search(surface):
            result = render_masked(surface, linked_fake or self._ensure_id(entity_id, type, surface, glyphsets))
        else:
            compact = self._ensure_id(entity_id, type, surface, glyphsets)
            result = reapply_layout(surface, compact)
        if not fits(result, glyphsets):
            raise RenderError(f"Fake for {entity_id} cannot be drawn with the document's font")
        return result

    def _ensure_id(self, entity_id: str, type: str, surface: str, glyphsets: GlyphSets) -> str:
        existing = self.vault.get_fake(entity_id)
        if existing is not None:
            return existing
        # Generate from the full (unmasked) form when one is known, so masked forms derive from it.
        full = [a for a in self.vault.aliases(entity_id) if not MASKED_SURFACE.search(a)]
        if full:
            surface = max(full, key=lambda a: (sum(c.isalnum() for c in a), a))
        norm = normalize(type, surface)

        def taken(candidate: str) -> bool:
            rendered = reapply_layout(surface, candidate)
            return (self.vault.is_fake_taken(candidate) or self.vault.is_real_value(candidate)
                    or not fits(rendered, glyphsets))

        if type == "iban":
            fake = fake_iban(self.secret, norm, taken)
        elif type == "card_number":
            fake = fake_card_number(self.secret, norm, taken)
        elif type == "routing_number":
            fake = fake_aba_routing(self.secret, norm, taken)
        elif type == "ssn":
            fake = fake_ssn(self.secret, norm, taken)
        elif type == "ein":
            fake = fake_ein(self.secret, norm, taken)
        elif type == "phone":
            keep = 1 if len(norm) == 11 and norm.startswith("1") else 0
            fake = fake_account_number(self.secret, norm, keep_prefix=keep, is_taken=taken)
        else:
            letters = len(re.match(r"[A-Z]*", norm).group(0))  # type: ignore[union-attr]
            fake = fake_account_number(self.secret, norm, keep_prefix=letters, is_taken=taken)
        self.vault.set_fake(entity_id, fake)
        return fake

    def _render_email(self, surface: str, glyphsets: GlyphSets) -> str:
        local, _, domain = surface.partition("@")
        parts = re.split(r"([._\-+])", local)
        out = []
        for part in parts:
            low = part.lower()
            if not part or part in "._-+":
                out.append(part)
            elif part.isalpha():
                kind = GIVEN if self.vault.get_token(GIVEN, low) is not None else SURNAME
                is_initial_surname = (  # "jsmith": initial + known surname
                    kind == SURNAME and len(low) > 1 and self.vault.get_token(SURNAME, low) is None
                    and self.vault.get_token(SURNAME, low[1:]) is not None
                )
                if is_initial_surname:
                    out.append(self.names.map_token(INITIAL, low[0]).lower() + self.names.map_token(SURNAME, low[1:]))
                    continue
                out.append(self.names.map_token(kind, part, self._token_accept([(part, g) for g in glyphsets]),
                                                self._token_score(part, glyphsets)))
            else:
                out.append(randomize_pattern(part, derive_rng(self.secret, "email_part", low)))
        if domain.lower() not in PUBLIC_EMAIL_DOMAINS:
            host, _, rest = domain.partition(".")
            host = self._render_tokens(host, [(host, SURNAME)], glyphsets) if host.isalpha() else host
            domain = f"{host}.{rest}" if rest else host
        return "".join(out) + "@" + domain

    def _render_address(self, entity_id: str, surface: str, glyphsets: GlyphSets) -> str:
        existing = self.vault.get_fake(entity_id)
        if existing is None:
            faker = Faker(self.locale)
            score = width_score(surface, glyphsets)
            options: list[str] = []
            for attempt in range(MAX_ATTEMPTS):
                faker.seed_instance(derive_rng(self.secret, "address", normalize("address", surface), attempt)
                                    .getrandbits(64))
                if CITY_LINE.search(surface):
                    candidate = f"{faker.city()}, {faker.state_abbr()} {faker.zipcode()}"
                else:
                    candidate = faker.street_address()
                candidate = match_case(surface, candidate) if surface.isupper() else candidate
                if fits(candidate, glyphsets) and not self.vault.is_fake_taken(candidate) \
                        and candidate not in options:
                    options.append(candidate)
                    if score is None or len(options) >= ADDRESS_POOL:
                        break
            if not options:
                raise FakeGenerationError(f"No address fake fits for {entity_id}")
            existing = min(options, key=score) if score is not None else options[0]
            self.vault.set_fake(entity_id, existing)
        return existing.upper() if surface.isupper() else existing

    def _render_dob(self, surface: str) -> str:
        for fmt in DATE_FORMATS:
            try:
                original = datetime.strptime(surface.strip(), fmt).date()
            except ValueError:
                continue
            return fake_date_of_birth(self.secret, original).strftime(fmt)
        raise RenderError("Unrecognized date of birth format")
