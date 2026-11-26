"""Per-client mapping vault: an SQLCipher-encrypted SQLite database.

The vault is the source of truth for every original-to-fake mapping of one client. It is a
re-identification key and must never be opened by AI tools or copied into a repository.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import sqlcipher3

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE entities (
    id         TEXT PRIMARY KEY,
    type       TEXT NOT NULL,
    role       TEXT,
    is_public  INTEGER NOT NULL DEFAULT 0,
    status     TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE TABLE aliases (
    id             INTEGER PRIMARY KEY,
    entity_id      TEXT NOT NULL REFERENCES entities(id),
    surface        TEXT NOT NULL,
    normalized     TEXT NOT NULL,
    first_seen_doc TEXT,
    UNIQUE (entity_id, surface)
);
CREATE INDEX aliases_normalized ON aliases(normalized);
CREATE TABLE tokens (
    kind           TEXT NOT NULL,
    original_token TEXT NOT NULL,
    fake_token     TEXT NOT NULL,
    PRIMARY KEY (kind, original_token),
    UNIQUE (kind, fake_token)
);
CREATE TABLE fakes (
    entity_id TEXT NOT NULL REFERENCES entities(id),
    form      TEXT NOT NULL,
    value     TEXT NOT NULL,
    PRIMARY KEY (entity_id, form)
);
CREATE INDEX fakes_value ON fakes(value);
CREATE TABLE occurrences (
    id        INTEGER PRIMARY KEY,
    entity_id TEXT NOT NULL REFERENCES entities(id),
    doc_id    TEXT NOT NULL REFERENCES documents(doc_id),
    locator   TEXT NOT NULL,
    action    TEXT NOT NULL
);
CREATE TABLE rules (
    id           INTEGER PRIMARY KEY,
    pattern      TEXT NOT NULL,
    pattern_kind TEXT NOT NULL,
    scope        TEXT NOT NULL,
    action       TEXT NOT NULL,
    author       TEXT,
    created_at   TEXT NOT NULL
);
CREATE TABLE documents (
    doc_id      TEXT PRIMARY KEY,
    sha256      TEXT NOT NULL UNIQUE,
    path        TEXT NOT NULL,
    format      TEXT NOT NULL,
    state       TEXT NOT NULL,
    gates       TEXT NOT NULL DEFAULT '{}',
    ingested_at TEXT NOT NULL
);
CREATE TABLE audit_log (
    id     INTEGER PRIMARY KEY,
    ts     TEXT NOT NULL,
    actor  TEXT NOT NULL,
    change TEXT NOT NULL
);
"""


class VaultError(Exception):
    pass


@dataclass(frozen=True)
class Entity:
    id: str
    type: str
    role: str | None
    is_public: bool
    status: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _quote_key(key: str) -> str:
    return "'" + key.replace("'", "''") + "'"


class Vault:
    def __init__(self, conn: sqlcipher3.Connection, actor: str = "system") -> None:
        self._conn = conn
        self.actor = actor

    # -- lifecycle ---------------------------------------------------------------------------

    @classmethod
    def _connect(cls, path: Path, key: str) -> sqlcipher3.Connection:
        conn = sqlcipher3.connect(str(path))
        conn.execute(f"PRAGMA key = {_quote_key(key)}")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @classmethod
    def create(cls, path: Path, key: str, client: str) -> Vault:
        if path.exists():
            raise VaultError(f"Vault already exists at {path}.")
        conn = cls._connect(path, key)
        with conn:
            conn.executescript(SCHEMA)
            conn.executemany(
                "INSERT INTO meta(key, value) VALUES (?, ?)",
                [("schema_version", str(SCHEMA_VERSION)), ("client", client), ("created_at", _now())],
            )
        vault = cls(conn)
        vault.audit({"event": "vault_created", "client": client})
        return vault

    @classmethod
    def open(cls, path: Path, key: str, actor: str = "system") -> Vault:
        if not path.exists():
            raise VaultError(f"No vault at {path}.")
        conn = cls._connect(path, key)
        try:
            version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        except sqlcipher3.DatabaseError as exc:
            conn.close()
            raise VaultError(f"Cannot open vault at {path}: wrong key or corrupt file.") from exc
        if version is None or int(version[0]) != SCHEMA_VERSION:
            conn.close()
            raise VaultError(f"Unsupported vault schema version {version}.")
        return cls(conn, actor=actor)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- meta / audit ------------------------------------------------------------------------

    def meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def audit(self, change: dict[str, Any]) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO audit_log(ts, actor, change) VALUES (?, ?, ?)",
                (_now(), self.actor, json.dumps(change, sort_keys=True)),
            )

    def audit_entries(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT ts, actor, change FROM audit_log ORDER BY id").fetchall()
        return [{"ts": ts, "actor": actor, "change": json.loads(change)} for ts, actor, change in rows]

    # -- entities and aliases ----------------------------------------------------------------

    def add_entity(self, type: str, role: str | None = None, is_public: bool = False) -> Entity:
        entity = Entity(id=f"ent_{uuid.uuid4().hex[:12]}", type=type, role=role,
                        is_public=is_public, status="active")
        with self._conn:
            self._conn.execute(
                "INSERT INTO entities(id, type, role, is_public, status, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (entity.id, type, role, int(is_public), entity.status, _now()),
            )
        self.audit({"event": "entity_added", "entity_id": entity.id, "type": type, "role": role})
        return entity

    def get_entity(self, entity_id: str) -> Entity | None:
        row = self._conn.execute(
            "SELECT id, type, role, is_public, status FROM entities WHERE id = ?", (entity_id,)
        ).fetchone()
        return Entity(row[0], row[1], row[2], bool(row[3]), row[4]) if row else None

    def add_alias(self, entity_id: str, surface: str, normalized: str, doc_id: str | None = None) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO aliases(entity_id, surface, normalized, first_seen_doc) VALUES (?, ?, ?, ?)",
                (entity_id, surface, normalized, doc_id),
            )

    def find_entities_by_normalized(self, normalized: str) -> list[Entity]:
        rows = self._conn.execute(
            """SELECT DISTINCT e.id, e.type, e.role, e.is_public, e.status
               FROM entities e JOIN aliases a ON a.entity_id = e.id
               WHERE a.normalized = ?""",
            (normalized,),
        ).fetchall()
        return [Entity(r[0], r[1], r[2], bool(r[3]), r[4]) for r in rows]

    def aliases(self, entity_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT surface FROM aliases WHERE entity_id = ? ORDER BY id", (entity_id,)
        ).fetchall()
        return [r[0] for r in rows]

    def all_private_aliases(self) -> list[tuple[str, str]]:
        """(surface, normalized) of every alias of a non-public entity; used by the leak gate."""
        return self._conn.execute(
            """SELECT a.surface, a.normalized FROM aliases a JOIN entities e ON a.entity_id = e.id
               WHERE e.is_public = 0 AND e.status = 'active'"""
        ).fetchall()

    # -- fakes and tokens --------------------------------------------------------------------

    def get_fake(self, entity_id: str, form: str = "full") -> str | None:
        row = self._conn.execute(
            "SELECT value FROM fakes WHERE entity_id = ? AND form = ?", (entity_id, form)
        ).fetchone()
        return row[0] if row else None

    def set_fake(self, entity_id: str, value: str, form: str = "full") -> None:
        if self.is_real_value(value):
            raise VaultError("Fake value collides with a real value in this client's vault.")
        owner = self._conn.execute(
            "SELECT entity_id FROM fakes WHERE value = ? AND form = ? AND entity_id != ?",
            (value, form, entity_id),
        ).fetchone()
        if owner:
            raise VaultError("Fake value is already assigned to another entity.")
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO fakes(entity_id, form, value) VALUES (?, ?, ?)",
                (entity_id, form, value),
            )
        self.audit({"event": "fake_set", "entity_id": entity_id, "form": form})

    def is_fake_taken(self, value: str) -> bool:
        return self._conn.execute("SELECT 1 FROM fakes WHERE value = ? LIMIT 1", (value,)).fetchone() is not None

    def is_real_value(self, value: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM aliases WHERE surface = ? OR normalized = ? LIMIT 1", (value, value)
        ).fetchone() is not None

    def get_token(self, kind: str, original: str) -> str | None:
        row = self._conn.execute(
            "SELECT fake_token FROM tokens WHERE kind = ? AND original_token = ?", (kind, original)
        ).fetchone()
        return row[0] if row else None

    def is_token_taken(self, kind: str, fake: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM tokens WHERE kind = ? AND (fake_token = ? OR original_token = ?) LIMIT 1",
            (kind, fake, fake),
        ).fetchone() is not None

    def set_token(self, kind: str, original: str, fake: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO tokens(kind, original_token, fake_token) VALUES (?, ?, ?)", (kind, original, fake)
            )
        self.audit({"event": "token_mapped", "kind": kind})

    # -- documents ---------------------------------------------------------------------------

    def register_document(self, sha256: str, path: str, format: str) -> str:
        existing = self._conn.execute("SELECT doc_id FROM documents WHERE sha256 = ?", (sha256,)).fetchone()
        if existing:
            return existing[0]
        doc_id = f"doc_{uuid.uuid4().hex[:12]}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO documents(doc_id, sha256, path, format, state, ingested_at) VALUES (?, ?, ?, ?, ?, ?)",
                (doc_id, sha256, path, format, "ingested", _now()),
            )
        self.audit({"event": "document_registered", "doc_id": doc_id, "format": format})
        return doc_id

    def has_document_hash(self, sha256: str) -> bool:
        return self._conn.execute("SELECT 1 FROM documents WHERE sha256 = ?", (sha256,)).fetchone() is not None

    def document_states(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT state, COUNT(*) FROM documents GROUP BY state").fetchall()
        return dict(rows)
