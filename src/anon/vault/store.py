"""Per-client mapping vault: an SQLCipher-encrypted SQLite database.

The vault is the source of truth for every original-to-fake mapping of one client. It is a
re-identification key and must never be opened by AI tools or copied into a repository.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self

import sqlcipher3

SCHEMA_VERSION = 4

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
    action    TEXT NOT NULL,
    surface    TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 1.0,
    detector   TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT 'auto',
    reason     TEXT NOT NULL DEFAULT ''
);
CREATE INDEX occurrences_doc ON occurrences(doc_id);
CREATE TABLE rules (
    id           INTEGER PRIMARY KEY,
    pattern      TEXT NOT NULL,
    pattern_kind TEXT NOT NULL,
    scope        TEXT NOT NULL,
    action       TEXT NOT NULL,
    entity_type  TEXT,
    role         TEXT,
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
CREATE TABLE gate_overrides (
    id          INTEGER PRIMARY KEY,
    doc_id      TEXT NOT NULL REFERENCES documents(doc_id),
    gate        TEXT NOT NULL,
    page        INTEGER,
    output_sha  TEXT NOT NULL,
    author      TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE audit_log (
    id     INTEGER PRIMARY KEY,
    ts     TEXT NOT NULL,
    actor  TEXT NOT NULL,
    change TEXT NOT NULL
);
"""


MIGRATIONS = {
    # from version -> statements bringing the schema to version + 1
    1: [
        "ALTER TABLE occurrences ADD COLUMN surface TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE occurrences ADD COLUMN confidence REAL NOT NULL DEFAULT 1.0",
        "ALTER TABLE occurrences ADD COLUMN detector TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE occurrences ADD COLUMN status TEXT NOT NULL DEFAULT 'auto'",
        "ALTER TABLE occurrences ADD COLUMN reason TEXT NOT NULL DEFAULT ''",
        "CREATE INDEX occurrences_doc ON occurrences(doc_id)",
    ],
    2: [
        "ALTER TABLE rules ADD COLUMN entity_type TEXT",
        "ALTER TABLE rules ADD COLUMN role TEXT",
    ],
    3: [
        """CREATE TABLE IF NOT EXISTS gate_overrides (id INTEGER PRIMARY KEY, doc_id TEXT NOT NULL REFERENCES documents(doc_id),
           gate TEXT NOT NULL, page INTEGER, output_sha TEXT NOT NULL, author TEXT, created_at TEXT NOT NULL)""",
    ],
}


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
        if version is None or int(version[0]) > SCHEMA_VERSION:
            conn.close()
            raise VaultError(f"Unsupported vault schema version {version}.")
        current = int(version[0])
        with conn:
            while current < SCHEMA_VERSION:
                for statement in MIGRATIONS[current]:
                    conn.execute(statement)
                current += 1
                conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(current),))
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

    def set_alias_normalized(self, entity_id: str, surface: str, normalized: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE aliases SET normalized = ? WHERE entity_id = ? AND surface = ?",
                               (normalized, entity_id, surface))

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

    def private_aliases_with_types(self) -> list[tuple[str, str, str, str]]:
        """(entity_id, type, surface, normalized) of every alias of an active private entity."""
        return self._conn.execute(
            """SELECT e.id, e.type, a.surface, a.normalized FROM aliases a JOIN entities e ON a.entity_id = e.id
               WHERE e.is_public = 0 AND e.status = 'active'"""
        ).fetchall()

    def public_aliases(self) -> list[str]:
        rows = self._conn.execute(
            """SELECT a.surface FROM aliases a JOIN entities e ON a.entity_id = e.id
               WHERE e.is_public = 1 AND e.status = 'active'"""
        ).fetchall()
        return [r[0] for r in rows]

    def merge_entities(self, source_id: str, target_id: str) -> None:
        """Fold ``source`` into ``target``: aliases and occurrences move, ``source`` is retired."""
        with self._conn:
            self._conn.execute(
                """INSERT OR IGNORE INTO aliases(entity_id, surface, normalized, first_seen_doc)
                   SELECT ?, surface, normalized, first_seen_doc FROM aliases WHERE entity_id = ?""",
                (target_id, source_id),
            )
            self._conn.execute("DELETE FROM aliases WHERE entity_id = ?", (source_id,))
            self._conn.execute("UPDATE occurrences SET entity_id = ? WHERE entity_id = ?", (target_id, source_id))
            self._conn.execute("DELETE FROM fakes WHERE entity_id = ?", (source_id,))
            self._conn.execute("UPDATE entities SET status = 'merged' WHERE id = ?", (source_id,))
            # Outputs rendered with the old mapping must be produced again.
            self._conn.execute(
                """UPDATE documents SET state = 'stale' WHERE state = 'verified' AND doc_id IN
                   (SELECT doc_id FROM occurrences WHERE entity_id = ?)""",
                (target_id,),
            )
        self.audit({"event": "entities_merged", "source": source_id, "target": target_id})

    def set_entity_public(self, entity_id: str, is_public: bool) -> None:
        with self._conn:
            self._conn.execute("UPDATE entities SET is_public = ? WHERE id = ?", (int(is_public), entity_id))
        self.audit({"event": "entity_public", "entity_id": entity_id, "is_public": is_public})

    def set_entity_type(self, entity_id: str, type: str) -> None:
        with self._conn:
            self._conn.execute("UPDATE entities SET type = ? WHERE id = ?", (type, entity_id))
        self.audit({"event": "entity_type", "entity_id": entity_id, "type": type})

    def set_entity_role(self, entity_id: str, role: str | None) -> None:
        with self._conn:
            self._conn.execute("UPDATE entities SET role = ? WHERE id = ?", (role, entity_id))
        self.audit({"event": "entity_role", "entity_id": entity_id, "role": role})

    def entities(self, status: str = "active") -> list[Entity]:
        rows = self._conn.execute(
            "SELECT id, type, role, is_public, status FROM entities WHERE status = ? ORDER BY rowid", (status,)
        ).fetchall()
        return [Entity(r[0], r[1], r[2], bool(r[3]), r[4]) for r in rows]

    def split_alias(self, entity_id: str, surface: str) -> Entity:
        """Move one alias, and the occurrences with that surface, to a new entity of the same type."""
        source = self.get_entity(entity_id)
        if source is None or surface not in self.aliases(entity_id):
            raise VaultError("No such alias on this entity.")
        if len(self.aliases(entity_id)) < 2:
            raise VaultError("An entity with a single alias cannot be split.")
        target = self.add_entity(source.type, role=source.role, is_public=source.is_public)
        with self._conn:
            self._conn.execute("UPDATE aliases SET entity_id = ? WHERE entity_id = ? AND surface = ?",
                               (target.id, entity_id, surface))
            self._conn.execute("UPDATE occurrences SET entity_id = ? WHERE entity_id = ? AND surface = ?",
                               (target.id, entity_id, surface))
            self._conn.execute("DELETE FROM fakes WHERE entity_id = ?", (entity_id,))
        self.mark_stale([entity_id, target.id])
        self.audit({"event": "alias_split", "source": entity_id, "target": target.id})
        return target

    def mark_stale(self, entity_ids: list[str]) -> None:
        """Verified documents that contain any of these entities must be produced again."""
        with self._conn:
            for eid in entity_ids:
                self._conn.execute(
                    """UPDATE documents SET state = 'stale' WHERE state = 'verified' AND doc_id IN
                       (SELECT doc_id FROM occurrences WHERE entity_id = ?)""",
                    (eid,),
                )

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

    def clear_fakes(self, entity_id: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM fakes WHERE entity_id = ?", (entity_id,))
        self.audit({"event": "fakes_cleared", "entity_id": entity_id})

    def fake_values(self) -> set[str]:
        return {r[0] for r in self._conn.execute("SELECT value FROM fakes").fetchall()}

    def original_tokens(self) -> list[str]:
        return [r[0] for r in self._conn.execute("SELECT original_token FROM tokens").fetchall()]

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
        """A fake token is unusable if it is already a fake or an original of its kind, or a word of any
        known alias. The last check matters because tokens are mapped lazily: "Williamson" may be mapped
        before "Shepherd" is, and must not get "Shepherd" when a real "Shepherd Family Trust" exists."""
        if self._conn.execute(
            "SELECT 1 FROM tokens WHERE kind = ? AND (fake_token = ? OR original_token = ?) LIMIT 1",
            (kind, fake, fake),
        ).fetchone() is not None:
            return True
        return self._is_alias_word(fake)

    def _is_alias_word(self, word: str) -> bool:
        word = word.lower()
        word_re = re.compile(rf"(?<![^\W\d_]){re.escape(word)}(?![^\W\d_])")
        rows = self._conn.execute(
            "SELECT surface FROM aliases WHERE instr(lower(surface), ?) > 0", (word,)
        ).fetchall()
        return any(word_re.search(r[0].lower()) for r in rows)

    def set_token(self, kind: str, original: str, fake: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO tokens(kind, original_token, fake_token) VALUES (?, ?, ?)", (kind, original, fake)
            )
        self.audit({"event": "token_mapped", "kind": kind})

    def override_token(self, kind: str, original: str, fake: str) -> None:
        """Set a reviewer-chosen fake for a name token, replacing any generated one."""
        if fake == original:
            raise VaultError("A fake token must differ from the original.")
        if fake in self.original_tokens():
            raise VaultError("Fake token collides with a real name token of this client.")
        owner = self._conn.execute(
            "SELECT original_token FROM tokens WHERE kind = ? AND fake_token = ? AND original_token != ?",
            (kind, fake, original),
        ).fetchone()
        if owner:
            raise VaultError("Fake token is already used for another name.")
        with self._conn:
            self._conn.execute("INSERT OR REPLACE INTO tokens(kind, original_token, fake_token) VALUES (?, ?, ?)",
                               (kind, original, fake))
        self.audit({"event": "token_overridden", "kind": kind})

    def delete_token(self, kind: str, original: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM tokens WHERE kind = ? AND original_token = ?", (kind, original))

    def token_map(self) -> list[tuple[str, str, str]]:
        return self._conn.execute("SELECT kind, original_token, fake_token FROM tokens").fetchall()

    # -- rules -------------------------------------------------------------------------------

    def add_rule(self, pattern: str, pattern_kind: str, action: str, entity_type: str | None = None,
                 role: str | None = None) -> int:
        with self._conn:
            cur = self._conn.execute(
                """INSERT INTO rules(pattern, pattern_kind, scope, action, entity_type, role, author, created_at)
                   VALUES (?, ?, 'client', ?, ?, ?, ?, ?)""",
                (pattern, pattern_kind, action, entity_type, role, self.actor, _now()),
            )
        self.audit({"event": "rule_added", "rule_id": cur.lastrowid, "action": action, "kind": pattern_kind})
        return int(cur.lastrowid)  # type: ignore[arg-type]

    def rules(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, pattern, pattern_kind, action, entity_type, role, author, created_at FROM rules ORDER BY id"
        ).fetchall()
        return [{"id": r[0], "pattern": r[1], "pattern_kind": r[2], "action": r[3], "entity_type": r[4],
                 "role": r[5], "author": r[6], "created_at": r[7], "scope": "client"} for r in rows]

    def delete_rule(self, rule_id: int) -> None:
        with self._conn:
            if self._conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,)).rowcount == 0:
                raise VaultError(f"No rule {rule_id}.")
        self.audit({"event": "rule_deleted", "rule_id": rule_id})

    # -- gate overrides ----------------------------------------------------------------------

    def add_gate_override(self, doc_id: str, gate: str, page: int | None, output_sha: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO gate_overrides(doc_id, gate, page, output_sha, author, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (doc_id, gate, page, output_sha, self.actor, _now()),
            )
        self.audit({"event": "gate_override", "doc_id": doc_id, "gate": gate, "page": page})

    def gate_overrides(self, doc_id: str, output_sha: str) -> dict[str, set[int | None]]:
        """Gate -> overridden pages (None: whole document) for this exact output file."""
        rows = self._conn.execute(
            "SELECT gate, page FROM gate_overrides WHERE doc_id = ? AND output_sha = ?", (doc_id, output_sha)
        ).fetchall()
        out: dict[str, set[int | None]] = {}
        for gate, page in rows:
            out.setdefault(gate, set()).add(page)
        return out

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

    def documents(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT doc_id, sha256, path, format, state, gates FROM documents ORDER BY rowid"
        ).fetchall()
        return [{"doc_id": r[0], "sha256": r[1], "path": r[2], "format": r[3], "state": r[4],
                 "gates": json.loads(r[5])} for r in rows]

    def document(self, doc_id: str) -> dict[str, Any] | None:
        return next((d for d in self.documents() if d["doc_id"] == doc_id), None)

    def set_document_state(self, doc_id: str, state: str, gates: dict[str, Any] | None = None) -> None:
        with self._conn:
            if gates is None:
                self._conn.execute("UPDATE documents SET state = ? WHERE doc_id = ?", (state, doc_id))
            else:
                self._conn.execute("UPDATE documents SET state = ?, gates = ? WHERE doc_id = ?",
                                   (state, json.dumps(gates, sort_keys=True), doc_id))
        self.audit({"event": "document_state", "doc_id": doc_id, "state": state})

    # -- occurrences -------------------------------------------------------------------------

    def replace_occurrences(self, doc_id: str, rows: list[dict[str, Any]]) -> None:
        """Replace all occurrences of a document, keeping earlier review decisions for identical ones."""
        previous = {
            (r["entity_id"], json.dumps(r["locator"], sort_keys=True)): (r["status"], r["action"])
            for r in self.occurrences(doc_id) if r["status"] in ("accepted", "rejected")
        }
        with self._conn:
            self._conn.execute("DELETE FROM occurrences WHERE doc_id = ?", (doc_id,))
            for row in rows:
                locator = json.dumps(row["locator"], sort_keys=True)
                status, action = previous.get((row["entity_id"], locator), (row["status"], row["action"]))
                self._conn.execute(
                    """INSERT INTO occurrences(entity_id, doc_id, locator, action, surface, confidence, detector,
                       status, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (row["entity_id"], doc_id, locator, action, row["surface"], row["confidence"],
                     row["detector"], status, row["reason"]),
                )

    def add_occurrences(self, doc_id: str, rows: list[dict[str, Any]]) -> list[int]:
        ids = []
        with self._conn:
            for row in rows:
                cur = self._conn.execute(
                    """INSERT INTO occurrences(entity_id, doc_id, locator, action, surface, confidence, detector,
                       status, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (row["entity_id"], doc_id, json.dumps(row["locator"], sort_keys=True), row["action"],
                     row["surface"], row["confidence"], row["detector"], row["status"], row["reason"]),
                )
                ids.append(int(cur.lastrowid))  # type: ignore[arg-type]
        return ids

    def set_entity_occurrences(self, entity_id: str, status: str, action: str) -> None:
        """One decision for every occurrence of an entity (signature rows keep their own action)."""
        with self._conn:
            self._conn.execute("UPDATE occurrences SET status = ?, action = ? WHERE entity_id = ?",
                               (status, action, entity_id))
        self.audit({"event": "review_entity", "entity_id": entity_id, "status": status, "action": action})

    def occurrences(self, doc_id: str | None = None, status: str | None = None,
                    entity_id: str | None = None) -> list[dict[str, Any]]:
        query = """SELECT o.id, o.entity_id, o.doc_id, o.locator, o.action, o.surface, o.confidence, o.detector,
                          o.status, o.reason, e.type FROM occurrences o JOIN entities e ON e.id = o.entity_id"""
        clauses, params = [], []
        if doc_id is not None:
            clauses.append("o.doc_id = ?")
            params.append(doc_id)
        if status is not None:
            clauses.append("o.status = ?")
            params.append(status)
        if entity_id is not None:
            clauses.append("o.entity_id = ?")
            params.append(entity_id)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        rows = self._conn.execute(query + " ORDER BY o.id", params).fetchall()
        return [{"id": r[0], "entity_id": r[1], "doc_id": r[2], "locator": json.loads(r[3]), "action": r[4],
                 "surface": r[5], "confidence": r[6], "detector": r[7], "status": r[8], "reason": r[9],
                 "type": r[10]} for r in rows]

    def set_occurrence_status(self, occurrence_ids: list[int], status: str, action: str | None = None) -> None:
        with self._conn:
            for oid in occurrence_ids:
                if action is None:
                    self._conn.execute("UPDATE occurrences SET status = ? WHERE id = ?", (status, oid))
                else:
                    self._conn.execute("UPDATE occurrences SET status = ?, action = ? WHERE id = ?",
                                       (status, action, oid))
        self.audit({"event": "review", "occurrences": occurrence_ids, "status": status, "action": action})

    def document_states(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT state, COUNT(*) FROM documents GROUP BY state").fetchall()
        return dict(rows)
