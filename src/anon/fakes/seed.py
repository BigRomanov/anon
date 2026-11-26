"""Deterministic randomness: the same client secret and original always yield the same candidates."""

from __future__ import annotations

import hashlib
import hmac
import random


def derive_rng(secret: bytes, kind: str, normalized: str, attempt: int = 0) -> random.Random:
    message = f"{kind}\x1f{normalized}\x1f{attempt}".encode()
    digest = hmac.new(secret, message, hashlib.sha256).digest()
    return random.Random(int.from_bytes(digest, "big"))
