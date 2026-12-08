"""Token-level name mapping, so derived forms stay consistent.

Given names and surnames map one to one through the vault's ``tokens`` table. Once "smith" maps to
"carter", every later form ("Smith Family Trust", "J. Smith", "john.smith@gmail.com") derives from it.
"""

from __future__ import annotations

import importlib
import re
import string
from collections.abc import Callable
from functools import cache
from typing import Protocol

from anon.fakes.identifiers import MAX_ATTEMPTS, FakeGenerationError
from anon.fakes.seed import derive_rng

GIVEN = "given"
INITIAL = "initial"
SURNAME = "surname"

PUBLIC_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "protonmail.com", "proton.me", "comcast.net",
})


@cache
def _name_lists(locale: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    provider = importlib.import_module(f"faker.providers.person.{locale}").Provider
    male = tuple(sorted(set(provider.first_names_male)))
    female = tuple(sorted(set(provider.first_names_female)))
    last = tuple(sorted(set(provider.last_names)))
    return male, female, last


def match_case(template: str, word: str) -> str:
    if template.isupper() and len(template) > 1:
        return word.upper()
    if template.islower():
        return word.lower()
    if template[:1].isupper():
        return word[:1].upper() + word[1:].lower()
    return word


SCORE_POOL = 40   # candidates compared when choosing a fake by width


class TokenStore(Protocol):
    """Persistence for the token map; implemented by :class:`anon.vault.Vault`."""

    def get_token(self, kind: str, original: str) -> str | None: ...
    def set_token(self, kind: str, original: str, fake: str) -> None: ...
    def is_token_taken(self, kind: str, fake: str) -> bool: ...


class NameMapper:
    def __init__(self, store: TokenStore, secret: bytes, locale: str = "en_US") -> None:
        self.store = store
        self.secret = secret
        self.locale = locale

    def _candidates(self, kind: str, original: str) -> tuple[str, ...]:
        male, female, last = _name_lists(self.locale)
        if kind == INITIAL:
            return tuple(string.ascii_uppercase)
        if kind == SURNAME:
            return last
        title = original.title()
        if title in male and title not in female:
            return male
        if title in female and title not in male:
            return female
        return male + female

    def map_token(self, kind: str, original: str, accept: Callable[[str], bool] | None = None,
                  score: Callable[[str], float] | None = None) -> str:
        """Return the fake for one name token, creating and storing it on first use.

        ``accept`` (lower-case candidate -> bool) restricts new mappings, e.g. to glyphs a font has.
        ``score`` (lower-case candidate -> float, lower is better) picks among the first acceptable
        candidates, e.g. the one closest in printed width to the original.
        """
        key = original.lower()
        existing = self.store.get_token(kind, key)
        if existing is not None:
            return match_case(original, existing)
        pool = self._candidates(kind, original)
        options: list[str] = []
        for attempt in range(MAX_ATTEMPTS):
            candidate = derive_rng(self.secret, f"name:{kind}", key, attempt).choice(pool)
            fake_key = candidate.lower()
            if fake_key in options or (accept is not None and not accept(fake_key)):
                continue
            if fake_key != key and not self.store.is_token_taken(kind, fake_key):
                options.append(fake_key)
                if score is None or len(options) >= SCORE_POOL:
                    break
        if not options:
            raise FakeGenerationError(f"No free {kind} token after {MAX_ATTEMPTS} attempts.")
        best = min(options, key=score) if score is not None else options[0]
        self.store.set_token(kind, key, best)
        return match_case(original, best)

    def map_given(self, original: str) -> str:
        return self.map_token(GIVEN, original)

    def map_surname(self, original: str) -> str:
        return self.map_token(SURNAME, original)

    def map_initial(self, original_initial: str, given: str | None = None, surname: str | None = None) -> str:
        """Initial of the mapped name it abbreviates, e.g. "J" for John -> "D" for Daniel."""
        source = given and self.map_given(given) or surname and self.map_surname(surname)
        if not source:
            raise ValueError("An initial needs the full token it abbreviates.")
        return match_case(original_initial, source[0])

    def map_email(self, email: str, given: str, surname: str) -> str:
        """Rebuild the local part from the mapped name, keeping its structure and separators."""
        local, _, domain = email.partition("@")
        fake_given = self.map_given(given).lower()
        fake_surname = self.map_surname(surname).lower()
        g, s = given.lower(), surname.lower()

        def replace_part(part: str) -> str:
            low = part.lower()
            if low == g:
                return fake_given
            if low == s:
                return fake_surname
            if low == g[:1]:
                return fake_given[:1]
            if low == g[:1] + s:
                return fake_given[:1] + fake_surname
            if low == g + s:
                return fake_given + fake_surname
            return part

        new_local = "".join(replace_part(p) for p in re.split(r"([._\-+])", local))
        if domain.lower() not in PUBLIC_EMAIL_DOMAINS:
            host, _, rest = domain.lower().partition(".")
            if s in host:
                host = host.replace(s, fake_surname)
            else:
                host = derive_rng(self.secret, "email_domain", domain.lower()).choice(
                    _name_lists(self.locale)[2]
                ).lower()
            domain = f"{host}.{rest}" if rest else host
        return f"{new_local}@{domain}"
