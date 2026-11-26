"""Check-digit algorithms for identifiers whose fakes must still validate."""

from __future__ import annotations

import string


def luhn_check_digit(payload: str) -> str:
    """Check digit to append to ``payload`` (digits only) so the whole passes Luhn."""
    total = 0
    for i, ch in enumerate(reversed(payload)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def luhn_valid(number: str) -> bool:
    digits = "".join(c for c in number if c.isdigit())
    return len(digits) > 1 and luhn_check_digit(digits[:-1]) == digits[-1]


def _iban_numeric(s: str) -> int:
    return int("".join(str(int(c, 36)) for c in s))


def iban_check_digits(country: str, bban: str) -> str:
    remainder = _iban_numeric(bban + country + "00") % 97
    return f"{98 - remainder:02d}"


def iban_valid(iban: str) -> bool:
    compact = iban.replace(" ", "").upper()
    if len(compact) < 5 or not all(c in string.ascii_uppercase + string.digits for c in compact):
        return False
    return _iban_numeric(compact[4:] + compact[:4]) % 97 == 1


ABA_WEIGHTS = (3, 7, 1, 3, 7, 1, 3, 7)


def aba_check_digit(first8: str) -> str:
    total = sum(int(d) * w for d, w in zip(first8, ABA_WEIGHTS, strict=True))
    return str((10 - total % 10) % 10)


def aba_valid(routing: str) -> bool:
    return len(routing) == 9 and routing.isdigit() and aba_check_digit(routing[:8]) == routing[8]
