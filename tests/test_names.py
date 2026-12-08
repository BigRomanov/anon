from __future__ import annotations

from pathlib import Path

import pytest

from anon.fakes.names import NameMapper, match_case
from anon.vault import Vault


@pytest.fixture
def mapper(tmp_path: Path, secret: bytes) -> NameMapper:
    return NameMapper(Vault.create(tmp_path / "vault.db", "k", "acme"), secret)


def test_surname_mapping_is_consistent_and_case_matched(mapper: NameMapper) -> None:
    fake = mapper.map_surname("Smith")
    assert fake != "Smith"
    assert mapper.map_surname("SMITH") == fake.upper()
    assert mapper.map_surname("smith") == fake.lower()


def test_mapping_survives_reopen(tmp_path: Path, secret: bytes) -> None:
    vault = Vault.create(tmp_path / "vault.db", "k", "acme")
    fake = NameMapper(vault, secret).map_surname("Smith")
    vault.close()
    with Vault.open(tmp_path / "vault.db", "k") as reopened:
        assert NameMapper(reopened, b"different-secret").map_surname("Smith") == fake


def test_mapping_is_injective(mapper: NameMapper) -> None:
    surnames = ["Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis", "Wilson"]
    fakes = [mapper.map_surname(s) for s in surnames]
    assert len(set(fakes)) == len(fakes)
    assert not {f.lower() for f in fakes} & {s.lower() for s in surnames}


def test_fake_never_reuses_a_word_of_an_unmapped_real_name(tmp_path: Path, secret: bytes) -> None:
    """Tokens are mapped lazily, so a fake must also avoid real names that have no mapping yet."""
    natural = NameMapper(Vault.create(tmp_path / "a.db", "k", "acme"), secret).map_surname("Williamson")
    vault = Vault.create(tmp_path / "b.db", "k", "acme")
    trust = vault.add_entity("investing_entity")
    vault.add_alias(trust.id, f"{natural} Family Trust", f"{natural.lower()} family trust")
    person = vault.add_entity("person")
    vault.add_alias(person.id, f"mark.{natural.lower()}@gmail.com", f"mark.{natural.lower()}@gmail.com")
    fake = NameMapper(vault, secret).map_surname("Williamson")
    assert fake.lower() != natural.lower()
    assert vault.is_token_taken("surname", natural.lower())
    assert not vault.is_token_taken("surname", "family" + "x")   # a word only counts when whole


def test_given_name_keeps_gender_when_known(mapper: NameMapper) -> None:
    from anon.fakes.names import _name_lists

    male, female, _ = _name_lists("en_US")
    assert mapper.map_given("Robert") in male
    assert mapper.map_given("Jennifer") in female


def test_derived_forms_share_tokens(mapper: NameMapper) -> None:
    fake_surname = mapper.map_surname("Smith")
    fake_given = mapper.map_given("John")
    assert mapper.map_initial("J", given="John") == fake_given[0]
    email = mapper.map_email("john.smith@gmail.com", "John", "Smith")
    assert email == f"{fake_given.lower()}.{fake_surname.lower()}@gmail.com"
    assert mapper.map_email("jsmith@gmail.com", "John", "Smith") == f"{fake_given[0].lower()}{fake_surname.lower()}@gmail.com"


def test_private_email_domain_is_replaced(mapper: NameMapper) -> None:
    fake_surname = mapper.map_surname("Smith").lower()
    email = mapper.map_email("john@smithfamilyoffice.com", "John", "Smith")
    assert email.endswith(f"@{fake_surname}familyoffice.com")
    other = mapper.map_email("john@acme-holdings.net", "John", "Smith")
    assert not other.endswith("acme-holdings.net") and other.endswith(".net")


@pytest.mark.parametrize("template, word, expected", [
    ("SMITH", "carter", "CARTER"), ("smith", "Carter", "carter"), ("Smith", "CARTER", "Carter"),
])
def test_match_case(template: str, word: str, expected: str) -> None:
    assert match_case(template, word) == expected
