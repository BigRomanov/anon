from __future__ import annotations

import re
from datetime import date

import pytest

from anon.fakes.checksums import aba_valid, iban_valid, luhn_valid
from anon.fakes.identifiers import (
    EIN_PREFIXES,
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
from anon.fakes.seed import derive_rng


def shape(value: str) -> str:
    return re.sub(r"[a-z]", "a", re.sub(r"[A-Z]", "A", re.sub(r"\d", "9", value)))


# -- checksums ---------------------------------------------------------------------------------


def test_known_check_digits() -> None:
    assert luhn_valid("4111 1111 1111 1111")
    assert not luhn_valid("4111 1111 1111 1112")
    assert iban_valid("GB82 WEST 1234 5698 7654 32")
    assert iban_valid("DE89370400440532013000")
    assert not iban_valid("GB82WEST12345698765433")
    assert aba_valid("026009593")
    assert not aba_valid("026009594")


# -- determinism -------------------------------------------------------------------------------


def test_rng_is_deterministic_per_secret_and_input(secret: bytes) -> None:
    a = derive_rng(secret, "k", "x").random()
    assert a == derive_rng(secret, "k", "x").random()
    assert a != derive_rng(secret, "k", "y").random()
    assert a != derive_rng(secret, "k", "x", attempt=1).random()
    assert a != derive_rng(b"other-secret", "k", "x").random()


@pytest.mark.parametrize(
    "generator, original",
    [
        (fake_account_number, "4471-882910"),
        (fake_card_number, "4111 1111 1111 1111"),
        (fake_iban, "GB82 WEST 1234 5698 7654 32"),
        (fake_aba_routing, "026009593"),
        (fake_ssn, "123-45-6789"),
        (fake_ein, "12-3456789"),
    ],
)
def test_generators_are_stable_and_preserve_shape(secret: bytes, generator, original: str) -> None:
    first = generator(secret, original)
    assert first == generator(secret, original)
    assert first != original
    assert shape(first) == shape(original)


# -- format and checksums ----------------------------------------------------------------------


def test_account_number_keeps_prefix(secret: bytes) -> None:
    fake = fake_account_number(secret, "ACC-4471-882910", keep_prefix=3)
    assert fake.startswith("ACC-")


def test_randomize_pattern_keeps_case_and_separators(secret: bytes) -> None:
    out = randomize_pattern("Ab-12/cD", derive_rng(secret, "t", "t"))
    assert shape(out) == "Aa-99/aA"


@pytest.mark.parametrize("original", ["4111 1111 1111 1111", "5500-0000-0000-0004", "378282246310005"])
def test_card_fakes_pass_luhn_and_keep_issuer(secret: bytes, original: str) -> None:
    for i in range(50):
        fake = fake_card_number(secret + bytes([i]), original)
        assert luhn_valid(fake)
        assert fake.replace(" ", "").replace("-", "")[:6] == original.replace(" ", "").replace("-", "")[:6]


@pytest.mark.parametrize("original", ["GB82 WEST 1234 5698 7654 32", "DE89370400440532013000", "FR1420041010050500013M02606"])
def test_iban_fakes_validate_and_keep_bank_code(secret: bytes, original: str) -> None:
    for i in range(50):
        fake = fake_iban(secret + bytes([i]), original)
        assert iban_valid(fake)
        compact = original.replace(" ", "")
        assert fake.replace(" ", "")[:2] == compact[:2]
        assert fake.replace(" ", "")[4:8] == compact[4:8]


def test_aba_fakes_validate_and_keep_routing_symbol(secret: bytes) -> None:
    for i in range(50):
        fake = fake_aba_routing(secret + bytes([i]), "026009593")
        assert aba_valid(fake)
        assert fake[:4] == "0260"


def test_ssn_fakes_use_never_issued_area(secret: bytes) -> None:
    for i in range(50):
        fake = fake_ssn(secret + bytes([i]), "123-45-6789")
        assert 900 <= int(fake[:3]) <= 999
        assert re.fullmatch(r"\d{3}-\d{2}-\d{4}", fake)
    assert re.fullmatch(r"\d{9}", fake_ssn(secret, "123456789"))


def test_ein_fakes_use_valid_prefix(secret: bytes) -> None:
    for i in range(50):
        assert fake_ein(secret + bytes([i]), "12-3456789")[:2] in EIN_PREFIXES


def test_is_taken_forces_a_different_candidate(secret: bytes) -> None:
    first = fake_account_number(secret, "4471-882910")
    second = fake_account_number(secret, "4471-882910", is_taken=lambda v: v == first)
    assert second != first
    assert shape(second) == shape(first)


def test_generation_gives_up_when_everything_is_taken(secret: bytes) -> None:
    with pytest.raises(FakeGenerationError):
        fake_account_number(secret, "12", is_taken=lambda v: True)


# -- masked forms and dates --------------------------------------------------------------------


def test_masked_form_uses_fake_tail() -> None:
    assert render_masked("****7890", "4471-882913") == "****2913"
    assert render_masked("XXXX-XX90", "4471-882913") == "XXXX-XX13"


def test_masked_form_longer_than_fake_fails() -> None:
    with pytest.raises(FakeGenerationError):
        render_masked("****123456", "1234")


def test_dob_shift_is_bounded_and_stable(secret: bytes) -> None:
    original = date(1961, 4, 12)
    fake = fake_date_of_birth(secret, original)
    assert fake != original
    assert abs((fake - original).days) <= 730
    assert fake == fake_date_of_birth(secret, original)
