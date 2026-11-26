"""Format-preserving fakes for account numbers and other identifiers.

Every generator keeps length, separators and the digit/letter pattern of the original. Generators
that take ``is_taken`` retry with a new deterministic attempt until the predicate is False, so a fake
never collides with a real value or with another entity's fake.
"""

from __future__ import annotations

import random
import string
from collections.abc import Callable
from datetime import date, timedelta

from anon.fakes.checksums import aba_check_digit, iban_check_digits, luhn_check_digit
from anon.fakes.seed import derive_rng

MAX_ATTEMPTS = 1000

# Leading BBAN characters that identify the bank (and branch) and are kept as-is.
IBAN_BANK_CODE_LENGTH = {
    "CH": 5, "DE": 8, "ES": 8, "FR": 10, "GB": 10, "IE": 10, "IT": 11, "LU": 3, "NL": 4,
}
DEFAULT_IBAN_BANK_CODE_LENGTH = 4

# Valid EIN prefixes (IRS campus assignment).
EIN_PREFIXES = tuple(
    f"{p:02d}" for p in [
        *range(1, 7), *range(10, 17), 20, 21, 22, 23, 24, 25, 26, 27, *range(30, 49), *range(50, 69),
        *range(71, 78), 80, 81, 82, 83, 84, 85, 86, 87, 88, 90, 91, 92, 93, 94, 95, 98, 99,
    ]
)

IsTaken = Callable[[str], bool]


class FakeGenerationError(Exception):
    pass


def _never_taken(_: str) -> bool:
    return False


def _generate(
    secret: bytes, kind: str, original: str, build: Callable[[random.Random], str], is_taken: IsTaken
) -> str:
    for attempt in range(MAX_ATTEMPTS):
        candidate = build(derive_rng(secret, kind, original, attempt))
        if candidate != original and not is_taken(candidate):
            return candidate
    raise FakeGenerationError(f"No free {kind} fake after {MAX_ATTEMPTS} attempts.")


def randomize_pattern(original: str, rng: random.Random, keep_prefix: int = 0) -> str:
    """Replace each digit with a digit and each letter with a letter of the same case."""
    out = []
    alnum_seen = 0
    for ch in original:
        if ch.isalnum():
            alnum_seen += 1
            if alnum_seen <= keep_prefix:
                out.append(ch)
                continue
        if ch.isdigit():
            out.append(rng.choice(string.digits))
        elif ch.isascii() and ch.isupper():
            out.append(rng.choice(string.ascii_uppercase))
        elif ch.isascii() and ch.islower():
            out.append(rng.choice(string.ascii_lowercase))
        else:
            out.append(ch)
    return "".join(out)


def _reapply_layout(template: str, compact: str) -> str:
    """Put ``compact`` (alphanumerics only) back into the separator layout of ``template``."""
    it = iter(compact)
    return "".join(next(it) if ch.isalnum() else ch for ch in template)


def fake_account_number(
    secret: bytes, original: str, keep_prefix: int = 0, is_taken: IsTaken = _never_taken
) -> str:
    return _generate(
        secret, "account_number", original, lambda rng: randomize_pattern(original, rng, keep_prefix), is_taken
    )


def fake_card_number(secret: bytes, original: str, is_taken: IsTaken = _never_taken) -> str:
    """Keep the 6-digit issuer prefix and length; random body; valid Luhn digit."""
    digits = "".join(c for c in original if c.isdigit())

    def build(rng: random.Random) -> str:
        body = digits[:6] + "".join(rng.choice(string.digits) for _ in range(len(digits) - 7))
        return _reapply_layout(original, body + luhn_check_digit(body))

    return _generate(secret, "card_number", original, build, is_taken)


def fake_iban(secret: bytes, original: str, is_taken: IsTaken = _never_taken) -> str:
    """Keep country and bank code; random account part; valid mod-97 check digits."""
    compact = original.replace(" ", "").upper()
    country, bban = compact[:2], compact[4:]
    keep = IBAN_BANK_CODE_LENGTH.get(country, DEFAULT_IBAN_BANK_CODE_LENGTH)

    def build(rng: random.Random) -> str:
        new_bban = randomize_pattern(bban, rng, keep_prefix=keep)
        return _reapply_layout(original.upper(), country + iban_check_digits(country, new_bban) + new_bban)

    return _generate(secret, "iban", compact, build, is_taken)


def fake_aba_routing(secret: bytes, original: str, is_taken: IsTaken = _never_taken) -> str:
    """Keep the 4-digit Federal Reserve routing symbol; random institution digits; valid checksum."""

    def build(rng: random.Random) -> str:
        first8 = original[:4] + "".join(rng.choice(string.digits) for _ in range(4))
        return first8 + aba_check_digit(first8)

    return _generate(secret, "aba_routing", original, build, is_taken)


def fake_ssn(secret: bytes, original: str, is_taken: IsTaken = _never_taken) -> str:
    """Area 900-999 (never issued as an SSN), same separators as the original."""

    def build(rng: random.Random) -> str:
        digits = f"{rng.randint(900, 999)}{rng.randint(1, 99):02d}{rng.randint(1, 9999):04d}"
        return _reapply_layout(original, digits)

    return _generate(secret, "ssn", original, build, is_taken)


def fake_ein(secret: bytes, original: str, is_taken: IsTaken = _never_taken) -> str:
    """Valid IRS prefix, random serial, same separators as the original."""

    def build(rng: random.Random) -> str:
        digits = rng.choice(EIN_PREFIXES) + f"{rng.randint(0, 9_999_999):07d}"
        return _reapply_layout(original, digits)

    return _generate(secret, "ein", original, build, is_taken)


def render_masked(masked: str, fake_full: str) -> str:
    """Render a masked form (e.g. ``****7890``) from the fake: visible digits come from the fake's tail."""
    visible = sum(c.isdigit() for c in masked)
    fake_digits = "".join(c for c in fake_full if c.isdigit())
    if visible > len(fake_digits):
        raise FakeGenerationError("Masked form shows more digits than the fake has.")
    tail = iter(fake_digits[len(fake_digits) - visible:])
    return "".join(next(tail) if c.isdigit() else c for c in masked)


def fake_date_of_birth(secret: bytes, original: date, max_shift_days: int = 730) -> date:
    rng = derive_rng(secret, "dob", original.isoformat())
    shift = 0
    while shift == 0:
        shift = rng.randint(-max_shift_days, max_shift_days)
    return original + timedelta(days=shift)
