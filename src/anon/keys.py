"""Per-client secrets stored in the OS keychain (macOS Keychain via ``keyring``).

Each client has two secrets: the SQLCipher vault key and the HMAC secret that seeds fake values.
"""

from __future__ import annotations

import secrets

import keyring

SERVICE = "anon-document-anonymizer"


class MissingSecretError(Exception):
    pass


def _username(client: str, purpose: str) -> str:
    return f"{client}:{purpose}"


def create_client_secrets(client: str) -> None:
    for purpose in ("vault-key", "hmac-secret"):
        if keyring.get_password(SERVICE, _username(client, purpose)) is None:
            keyring.set_password(SERVICE, _username(client, purpose), secrets.token_hex(32))


def _get(client: str, purpose: str) -> str:
    value = keyring.get_password(SERVICE, _username(client, purpose))
    if value is None:
        raise MissingSecretError(f"No {purpose} for client {client!r} in the keychain.")
    return value


def vault_key(client: str) -> str:
    return _get(client, "vault-key")


def hmac_secret(client: str) -> bytes:
    return bytes.fromhex(_get(client, "hmac-secret"))
