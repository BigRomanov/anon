from __future__ import annotations

from pathlib import Path

import pytest

from anon.vault import Vault, VaultError


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault.create(tmp_path / "vault.db", "test-key", "acme")


def test_vault_file_is_encrypted(tmp_path: Path, vault: Vault) -> None:
    entity = vault.add_entity("person", role="investor")
    vault.add_alias(entity.id, "Megan Smith", "megan smith")
    vault.close()
    raw = (tmp_path / "vault.db").read_bytes()
    assert not raw.startswith(b"SQLite format 3")
    assert b"Megan Smith" not in raw


def test_wrong_key_rejected(tmp_path: Path, vault: Vault) -> None:
    vault.close()
    with pytest.raises(VaultError, match="wrong key"):
        Vault.open(tmp_path / "vault.db", "other-key")


def test_reopen_keeps_data(tmp_path: Path, vault: Vault) -> None:
    entity = vault.add_entity("account_id")
    vault.add_alias(entity.id, "1234-567890", "1234567890")
    vault.set_fake(entity.id, "8821-004417")
    vault.close()
    with Vault.open(tmp_path / "vault.db", "test-key") as reopened:
        [found] = reopened.find_entities_by_normalized("1234567890")
        assert found.id == entity.id
        assert reopened.get_fake(entity.id) == "8821-004417"


def test_fake_cannot_equal_real_value(vault: Vault) -> None:
    a = vault.add_entity("account_id")
    vault.add_alias(a.id, "1111-222222", "1111222222")
    b = vault.add_entity("account_id")
    with pytest.raises(VaultError, match="real value"):
        vault.set_fake(b.id, "1111-222222")


def test_two_entities_cannot_share_a_fake(vault: Vault) -> None:
    a = vault.add_entity("account_id")
    b = vault.add_entity("account_id")
    vault.set_fake(a.id, "9999-000000")
    with pytest.raises(VaultError, match="another entity"):
        vault.set_fake(b.id, "9999-000000")


def test_private_aliases_exclude_public_entities(vault: Vault) -> None:
    private = vault.add_entity("person", role="investor")
    vault.add_alias(private.id, "Megan Smith", "megan smith")
    public = vault.add_entity("organization", is_public=True)
    vault.add_alias(public.id, "Meridian Capital Management LLC", "meridian capital management llc")
    assert vault.all_private_aliases() == [("Megan Smith", "megan smith")]


def test_register_document_is_idempotent_by_hash(vault: Vault) -> None:
    first = vault.register_document("abc", "originals/a.pdf", "pdf")
    second = vault.register_document("abc", "originals/a-copy.pdf", "pdf")
    assert first == second
    assert vault.document_states() == {"ingested": 1}


def test_audit_log_never_contains_original_values(vault: Vault) -> None:
    entity = vault.add_entity("person", role="investor")
    vault.add_alias(entity.id, "Megan Smith", "megan smith")
    vault.set_fake(entity.id, "Laura Carter")
    events = [e["change"]["event"] for e in vault.audit_entries()]
    assert events == ["vault_created", "entity_added", "fake_set"]
    assert "Megan" not in str(vault.audit_entries())
