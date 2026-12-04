"""SQLite persistence for sessions, messages, and the audit log.

The database is deliberately small and local.  It is the durable counterpart
to ``ashra.sessions.SessionStore``: the in-memory store stays useful for tests
and one-off scripts, while the API injects ``SQLiteSessionStore`` so a browser
reload no longer loses the conversation.

Every connection is opened per operation.  SQLite's WAL mode plus a busy
timeout keeps concurrent request handlers from stepping on each other without
holding a process-wide lock during model calls.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .sessions import SESSION_RE

SCHEMA_VERSION = 7
DEFAULT_TTL_SECONDS = 6 * 60 * 60
DEFAULT_APPROVAL_TTL_SECONDS = 15 * 60
IRREVERSIBLE_APPROVAL_TTL_SECONDS = 5 * 60
DEFAULT_MAX_MESSAGES = 8
GENESIS_HASH = "0" * 64
AUDIT_PREVIEW_CHARS = 2_000
AUDIT_DETAIL_CHARS = 4_000

# Audit detail is written from many paths, including tool arguments and mail
# previews.  These keys are never stored, even truncated.
_SECRET_DETAIL_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "authorization",
        "cookie",
        "set-cookie",
        "credential",
        "credentials",
        "password",
        "passphrase",
        "private_key",
        "secret",
        "token",
        "attachment",
        "attachments",
    }
)


class Database:
    """A tiny SQLite wrapper with explicit, short-lived connections."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._initialized = False
        self.fts_enabled = False

    # ------------------------------------------------------------------
    # connection / schema
    # ------------------------------------------------------------------
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path), timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        """Create the data directory and schema. Safe to call repeatedly."""
        with self._lock:
            if self._initialized:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as connection:
                # A pre-migration backup must run before any write or schema
                # statement: SQLite's backup API cannot copy a database while
                # the source connection is writing.
                existing = int(
                    connection.execute("PRAGMA user_version").fetchone()[0]
                )
                if existing > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema v{existing} is newer than this build "
                        f"(v{SCHEMA_VERSION})."
                    )
                if 0 < existing < SCHEMA_VERSION:
                    connection.commit()
                    self._backup_before_migration(connection, existing)
                connection.execute("PRAGMA journal_mode = WAL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS sessions (
                        id TEXT PRIMARY KEY,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL
                            REFERENCES sessions(id) ON DELETE CASCADE,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );

                    CREATE INDEX IF NOT EXISTS idx_messages_session
                        ON messages(session_id, id);

                    CREATE TABLE IF NOT EXISTS audit_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        created_at REAL NOT NULL,
                        event TEXT NOT NULL,
                        action TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'ok',
                        actor TEXT NOT NULL DEFAULT 'local',
                        permission TEXT,
                        request_id TEXT,
                        session_id TEXT,
                        reason_code TEXT,
                        evidence_json TEXT,
                        prev_hash TEXT,
                        hash TEXT,
                        detail TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_audit_created
                        ON audit_events(created_at DESC);

                    CREATE TABLE IF NOT EXISTS approvals (
                        id TEXT PRIMARY KEY,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        session_id TEXT,
                        tool TEXT NOT NULL,
                        arguments TEXT NOT NULL,
                        arguments_hash TEXT,
                        action_hash TEXT,
                        permission TEXT,
                        request_id TEXT,
                        question TEXT,
                        state TEXT,
                        result TEXT,
                        risk TEXT NOT NULL DEFAULT 'normal',
                        expires_at REAL,
                        consumed_at REAL
                    );

                    CREATE INDEX IF NOT EXISTS idx_approvals_status
                        ON approvals(status, created_at DESC);

                    CREATE TABLE IF NOT EXISTS memories (
                        id TEXT PRIMARY KEY,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL,
                        kind TEXT NOT NULL,
                        content TEXT NOT NULL,
                        normalized TEXT NOT NULL,
                        entities TEXT NOT NULL DEFAULT '[]',
                        source TEXT NOT NULL DEFAULT 'manual',
                        source_ref TEXT,
                        confidence REAL NOT NULL DEFAULT 0.5,
                        sensitivity TEXT NOT NULL DEFAULT 'internal',
                        status TEXT NOT NULL DEFAULT 'proposed',
                        pinned INTEGER NOT NULL DEFAULT 0,
                        reinforcement INTEGER NOT NULL DEFAULT 1,
                        metadata TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_memories_status
                        ON memories(status, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_memories_kind
                        ON memories(kind, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_memories_source_ref
                        ON memories(source_ref);

                    CREATE TABLE IF NOT EXISTS memory_links (
                        source TEXT NOT NULL,
                        target TEXT NOT NULL,
                        kind TEXT NOT NULL DEFAULT 'shared_entity',
                        weight REAL NOT NULL DEFAULT 1.0,
                        PRIMARY KEY (source, target, kind)
                    );

                    CREATE INDEX IF NOT EXISTS idx_memory_links_source
                        ON memory_links(source);
                    CREATE INDEX IF NOT EXISTS idx_memory_links_target
                        ON memory_links(target);

                    CREATE TABLE IF NOT EXISTS memory_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        memory_id TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        event TEXT NOT NULL,
                        detail TEXT
                    );

                    CREATE INDEX IF NOT EXISTS idx_memory_events_memory
                        ON memory_events(memory_id, id);

                    CREATE TABLE IF NOT EXISTS connectors (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        credential_ref TEXT,
                        scopes TEXT NOT NULL DEFAULT '{}',
                        capabilities TEXT NOT NULL DEFAULT '{}',
                        status TEXT NOT NULL DEFAULT 'unknown',
                        error TEXT,
                        last_sync_at REAL,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS sources (
                        id TEXT PRIMARY KEY,
                        connector_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        external_id TEXT,
                        thread_id TEXT,
                        subject TEXT,
                        occurred_at REAL,
                        local_path TEXT,
                        sensitivity TEXT NOT NULL DEFAULT 'private',
                        metadata TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_identity
                        ON sources(connector_id, kind, external_id)
                        WHERE external_id IS NOT NULL;

                    CREATE INDEX IF NOT EXISTS idx_sources_connector
                        ON sources(connector_id, occurred_at DESC);

                    -- Schema v5.  Email is cached locally, encrypted with the
                    -- cipher in ashra.crypto; the row keeps only a hash and a
                    -- size so retention can be enforced without decrypting.
                    CREATE TABLE IF NOT EXISTS connector_cursors (
                        connector_id TEXT NOT NULL,
                        folder TEXT NOT NULL,
                        uidvalidity INTEGER,
                        uid INTEGER NOT NULL DEFAULT 0,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (connector_id, folder)
                    );

                    CREATE TABLE IF NOT EXISTS mail_messages (
                        id TEXT PRIMARY KEY,
                        source_id TEXT NOT NULL,
                        connector_id TEXT NOT NULL,
                        external_id TEXT NOT NULL,
                        thread_id TEXT,
                        folder TEXT,
                        uid INTEGER,
                        from_addr TEXT,
                        to_addrs TEXT,
                        subject TEXT,
                        occurred_at REAL,
                        body_cipher BLOB NOT NULL,
                        body_hash TEXT NOT NULL,
                        body_chars INTEGER NOT NULL DEFAULT 0,
                        attachments TEXT,
                        attachment_count INTEGER NOT NULL DEFAULT 0,
                        sensitivity TEXT NOT NULL DEFAULT 'private',
                        cached_at REAL NOT NULL,
                        purged_at REAL
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_mail_identity
                        ON mail_messages(connector_id, external_id);

                    CREATE INDEX IF NOT EXISTS idx_mail_thread
                        ON mail_messages(thread_id, occurred_at DESC);

                    CREATE INDEX IF NOT EXISTS idx_mail_cached
                        ON mail_messages(cached_at);

                    -- A proposal is a structured suggestion that is not yet a
                    -- task or a memory.  Email creates these; the owner decides.
                    CREATE TABLE IF NOT EXISTS proposals (
                        id TEXT PRIMARY KEY,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        detail TEXT NOT NULL DEFAULT '',
                        person TEXT,
                        due_at REAL,
                        confidence REAL NOT NULL DEFAULT 0.5,
                        sensitivity TEXT NOT NULL DEFAULT 'private',
                        status TEXT NOT NULL DEFAULT 'proposed',
                        source_id TEXT,
                        connector_id TEXT,
                        origin TEXT NOT NULL DEFAULT 'manual',
                        fingerprint TEXT,
                        decided_at REAL
                    );

                    CREATE UNIQUE INDEX IF NOT EXISTS idx_proposals_fingerprint
                        ON proposals(fingerprint)
                        WHERE fingerprint IS NOT NULL;

                    CREATE INDEX IF NOT EXISTS idx_proposals_status
                        ON proposals(status, created_at DESC);
                    """
                )
                # FTS5 is optional: some Python builds ship SQLite without it.
                # The memory store falls back to a full scan when unavailable.
                try:
                    connection.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts "
                        "USING fts5(content, memory_id UNINDEXED)"
                    )
                    self.fts_enabled = True
                except sqlite3.OperationalError:
                    self.fts_enabled = False
                # Serialize the migration itself across processes: the CLI and
                # the server can open the same database at the same time.
                connection.execute("BEGIN IMMEDIATE")
                current = int(
                    connection.execute("PRAGMA user_version").fetchone()[0]
                )
                if current > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema v{current} is newer than this build "
                        f"(v{SCHEMA_VERSION})."
                    )
                migrated = 0 < current < SCHEMA_VERSION
                self._migrate(connection, current)
                if current != SCHEMA_VERSION:
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                if migrated:
                    result = connection.execute("PRAGMA integrity_check").fetchone()[0]
                    if str(result) != "ok":
                        raise RuntimeError(
                            f"Database integrity check failed: {result}"
                        )
            self._initialized = True

    @staticmethod
    def arguments_hash(arguments: dict[str, Any] | None) -> str:
        """Return a stable digest of a tool-call argument object."""
        canonical = json.dumps(
            arguments or {},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def action_hash(
        tool: str,
        arguments_hash: str,
        permission: str | None,
        risk: str,
    ) -> str:
        """Bind a tool, its arguments, and its authority to one digest."""
        canonical = json.dumps(
            {
                "tool": str(tool),
                "arguments_hash": str(arguments_hash),
                "permission": permission,
                "risk": str(risk),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection,
        table: str,
        column: str,
        ddl: str,
    ) -> None:
        columns = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def _migrate(self, connection: sqlite3.Connection, current: int) -> None:
        """Apply additive, forward-only migrations to an existing database.

        ``CREATE TABLE IF NOT EXISTS`` never evolves an existing table, so any
        column added after a database was created must be introduced here.
        """
        if current < 4:
            # Schema v4 replaced the old three-value sensitivity vocabulary
            # with the five classes used by the privacy router.
            connection.execute(
                "UPDATE memories SET sensitivity = 'internal' "
                "WHERE sensitivity = 'normal'"
            )
        if current < 6:
            self._ensure_column(connection, "approvals", "arguments_hash", "TEXT")
            rows = connection.execute(
                "SELECT id, arguments FROM approvals WHERE arguments_hash IS NULL"
            ).fetchall()
            for row in rows:
                try:
                    arguments = json.loads(row["arguments"])
                except (TypeError, ValueError):
                    arguments = {}
                connection.execute(
                    "UPDATE approvals SET arguments_hash = ? WHERE id = ?",
                    (self.arguments_hash(arguments), row["id"]),
                )
        if current < 7:
            self._ensure_column(connection, "audit_events", "reason_code", "TEXT")
            self._ensure_column(connection, "audit_events", "evidence_json", "TEXT")
            self._ensure_column(connection, "audit_events", "prev_hash", "TEXT")
            self._ensure_column(connection, "audit_events", "hash", "TEXT")
            self._ensure_column(
                connection,
                "approvals",
                "risk",
                "TEXT NOT NULL DEFAULT 'normal'",
            )
            self._ensure_column(connection, "approvals", "expires_at", "REAL")
            self._ensure_column(connection, "approvals", "consumed_at", "REAL")
            self._ensure_column(connection, "approvals", "action_hash", "TEXT")
            self._backfill_audit_chain(connection)
            self._backfill_approval_expiry(connection)
            self._backfill_approval_action_hash(connection)

    def _backup_before_migration(
        self,
        connection: sqlite3.Connection,
        current: int,
    ) -> Path:
        """Write a consistent copy of the database before a schema change."""
        directory = self.path.parent / "backups"
        directory.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        stem = f"ashra-v{current}-{stamp}"
        destination = directory / f"{stem}.db"
        index = 1
        while destination.exists():
            destination = directory / f"{stem}-{index}.db"
            index += 1
        target = sqlite3.connect(str(destination))
        try:
            connection.backup(target)
        finally:
            target.close()
        self._prune_backups(directory)
        return destination

    @staticmethod
    def _prune_backups(directory: Path, keep: int = 5) -> None:
        dated: list[tuple[float, Path]] = []
        for item in directory.glob("ashra-v*.db"):
            try:
                dated.append((item.stat().st_mtime, item))
            except OSError:
                continue
        dated.sort(reverse=True)
        for _mtime, stale in dated[keep:]:
            try:
                stale.unlink()
            except OSError:
                pass

    @staticmethod
    def _audit_hash(payload: dict[str, Any], prev_hash: str) -> str:
        canonical = json.dumps(
            {"payload": payload, "prev_hash": prev_hash},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _redact_detail(value: Any, depth: int = 0) -> Any:
        """Drop secret fields and cap every preview before it is stored."""
        if depth > 8:
            return "[truncated]"
        if isinstance(value, dict):
            redacted: dict[str, Any] = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= 100:
                    redacted["…"] = "[truncated]"
                    break
                name = str(key)
                if name.strip().lower() in _SECRET_DETAIL_KEYS:
                    redacted[name] = "[redacted]"
                else:
                    redacted[name] = Database._redact_detail(item, depth + 1)
            return redacted
        if isinstance(value, (list, tuple)):
            return [
                Database._redact_detail(item, depth + 1)
                for item in list(value)[:50]
            ]
        if isinstance(value, str):
            if len(value) > AUDIT_PREVIEW_CHARS:
                return value[:AUDIT_PREVIEW_CHARS] + "…"
            return value
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return str(value)[:AUDIT_PREVIEW_CHARS]

    def _backfill_audit_chain(self, connection: sqlite3.Connection) -> None:
        rows = connection.execute(
            "SELECT * FROM audit_events ORDER BY id ASC"
        ).fetchall()
        previous = GENESIS_HASH
        for row in rows:
            payload = {
                "id": int(row["id"]),
                "created_at": float(row["created_at"]),
                "event": str(row["event"]),
                "action": str(row["action"]),
                "status": str(row["status"]),
                "actor": str(row["actor"]),
                "permission": row["permission"],
                "request_id": row["request_id"],
                "session_id": row["session_id"],
                "reason_code": row["reason_code"],
                "evidence_json": row["evidence_json"],
                "detail": row["detail"],
            }
            digest = self._audit_hash(payload, previous)
            connection.execute(
                "UPDATE audit_events SET prev_hash = ?, hash = ? WHERE id = ?",
                (previous, digest, row["id"]),
            )
            previous = digest

    def _backfill_approval_expiry(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            "UPDATE approvals SET risk = 'normal' WHERE risk IS NULL"
        )
        connection.execute(
            "UPDATE approvals SET expires_at = created_at + ? "
            "WHERE expires_at IS NULL",
            (DEFAULT_APPROVAL_TTL_SECONDS,),
        )

    def _backfill_approval_action_hash(
        self,
        connection: sqlite3.Connection,
    ) -> None:
        rows = connection.execute(
            "SELECT id, tool, arguments_hash, permission, risk FROM approvals "
            "WHERE action_hash IS NULL"
        ).fetchall()
        for row in rows:
            connection.execute(
                "UPDATE approvals SET action_hash = ? WHERE id = ?",
                (
                    self.action_hash(
                        row["tool"],
                        row["arguments_hash"] or "",
                        row["permission"],
                        row["risk"] or "normal",
                    ),
                    row["id"],
                ),
            )

    # ------------------------------------------------------------------
    # sessions and messages
    # ------------------------------------------------------------------
    def ensure_session(self, session_id: str | None = None) -> str:
        self.initialize()
        now = time.time()
        with self._lock, self._connect() as connection:
            if session_id and SESSION_RE.match(session_id):
                connection.execute(
                    """
                    INSERT INTO sessions (id, created_at, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    (session_id, now, now),
                )
                return session_id

            new_id = uuid.uuid4().hex
            connection.execute(
                "INSERT INTO sessions (id, created_at, updated_at) VALUES (?, ?, ?)",
                (new_id, now, now),
            )
            return new_id

    def history(self, session_id: str, limit: int | None = None) -> list[dict[str, str]]:
        self.initialize()
        with self._lock, self._connect() as connection:
            if limit is None:
                rows = connection.execute(
                    "SELECT role, content FROM messages "
                    "WHERE session_id = ? ORDER BY id",
                    (session_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT role, content FROM messages "
                    "WHERE session_id = ? ORDER BY id DESC LIMIT ?",
                    (session_id, max(1, int(limit))),
                ).fetchall()
                rows = list(reversed(rows))
        return [{"role": row["role"], "content": row["content"]} for row in rows]

    def append_exchange(
        self,
        session_id: str,
        user: str,
        assistant: str,
        max_messages: int = DEFAULT_MAX_MESSAGES,
    ) -> None:
        self.initialize()
        now = time.time()
        keep = max(2, int(max_messages))
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO sessions (id, created_at, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at",
                (session_id, now, now),
            )
            connection.executemany(
                "INSERT INTO messages (session_id, role, content, created_at) "
                "VALUES (?, ?, ?, ?)",
                [
                    (session_id, "user", user, now),
                    (session_id, "assistant", assistant, now),
                ],
            )
            connection.execute(
                """
                DELETE FROM messages
                WHERE session_id = ?
                  AND id NOT IN (
                      SELECT id FROM messages
                      WHERE session_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (session_id, session_id, keep),
            )

    def prune_sessions(self, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> int:
        self.initialize()
        cutoff = time.time() - max(60, int(ttl_seconds))
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM sessions WHERE updated_at < ?",
                (cutoff,),
            )
            return int(cursor.rowcount or 0)

    def count_sessions(self) -> int:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()
        return int(row["n"] if row else 0)

    def count_messages(self) -> int:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS n FROM messages").fetchone()
        return int(row["n"] if row else 0)

    def recent_sessions(self, limit: int = 8) -> list[dict[str, Any]]:
        """Return recent conversations with a preview of the last exchange."""
        self.initialize()
        limit = max(1, min(50, int(limit)))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    s.id,
                    s.created_at,
                    s.updated_at,
                    (
                        SELECT content FROM messages m
                        WHERE m.session_id = s.id AND m.role = 'user'
                        ORDER BY m.id DESC LIMIT 1
                    ) AS last_question,
                    (
                        SELECT content FROM messages m
                        WHERE m.session_id = s.id AND m.role = 'assistant'
                        ORDER BY m.id DESC LIMIT 1
                    ) AS last_answer,
                    (
                        SELECT COUNT(*) FROM messages m
                        WHERE m.session_id = s.id
                    ) AS message_count
                FROM sessions s
                WHERE EXISTS (
                    SELECT 1 FROM messages m WHERE m.session_id = s.id
                )
                ORDER BY s.updated_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        return [
            {
                "id": row["id"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "last_question": row["last_question"] or "",
                "last_answer": row["last_answer"] or "",
                "messages": int(row["message_count"] or 0),
            }
            for row in rows
        ]

    # ------------------------------------------------------------------
    # audit
    # ------------------------------------------------------------------
    def record_audit(
        self,
        event: str,
        action: str,
        *,
        status: str = "ok",
        actor: str = "local",
        permission: str | None = None,
        request_id: str | None = None,
        session_id: str | None = None,
        reason_code: str | None = None,
        evidence: Any = None,
        detail: Any = None,
    ) -> int:
        """Append one audit event and link it to the previous row's hash.

        The write transaction starts before the previous hash is read, so two
        processes cannot extend the same chain from the same parent.
        """
        self.initialize()
        created_at = time.time()
        payload: str | None = None
        if detail is not None:
            payload = json.dumps(
                self._redact_detail(detail),
                ensure_ascii=False,
                default=str,
            )
            if len(payload) > AUDIT_DETAIL_CHARS:
                payload = json.dumps(
                    {
                        "truncated": True,
                        "preview": payload[: AUDIT_DETAIL_CHARS - 64],
                    },
                    ensure_ascii=False,
                )
        evidence_payload: str | None = None
        if evidence is not None:
            evidence_payload = json.dumps(
                self._redact_detail(evidence),
                ensure_ascii=False,
                default=str,
            )
            if len(evidence_payload) > AUDIT_DETAIL_CHARS:
                evidence_payload = evidence_payload[:AUDIT_DETAIL_CHARS] + "…"

        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            last = connection.execute(
                "SELECT hash FROM audit_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last["hash"] or GENESIS_HASH) if last else GENESIS_HASH
            cursor = connection.execute(
                """
                INSERT INTO audit_events
                    (created_at, event, action, status, actor,
                     permission, request_id, session_id,
                     reason_code, evidence_json, prev_hash, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    str(event),
                    str(action),
                    str(status),
                    str(actor),
                    permission,
                    request_id,
                    session_id,
                    reason_code,
                    evidence_payload,
                    prev_hash,
                    payload,
                ),
            )
            row_id = int(cursor.lastrowid or 0)
            digest = self._audit_hash(
                {
                    "id": row_id,
                    "created_at": created_at,
                    "event": str(event),
                    "action": str(action),
                    "status": str(status),
                    "actor": str(actor),
                    "permission": permission,
                    "request_id": request_id,
                    "session_id": session_id,
                    "reason_code": reason_code,
                    "evidence_json": evidence_payload,
                    "detail": payload,
                },
                prev_hash,
            )
            connection.execute(
                "UPDATE audit_events SET hash = ? WHERE id = ?",
                (digest, row_id),
            )
            return row_id

    def verify_audit_chain(self) -> dict[str, Any]:
        """Recompute the audit chain and report the first broken row.

        The chain proves tampering with a stored row.  It cannot prove that a
        later row was deleted, because there is no external anchor.
        """
        self.initialize()
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_events ORDER BY id ASC"
            ).fetchall()

        previous = GENESIS_HASH
        checked = 0
        for row in rows:
            if not row["hash"]:
                return {
                    "ok": False,
                    "checked": checked,
                    "first_bad_id": row["id"],
                    "reason": "missing_hash",
                }
            if str(row["prev_hash"] or "") != previous:
                return {
                    "ok": False,
                    "checked": checked,
                    "first_bad_id": row["id"],
                    "reason": "prev_hash",
                }
            payload = {
                "id": int(row["id"]),
                "created_at": float(row["created_at"]),
                "event": str(row["event"]),
                "action": str(row["action"]),
                "status": str(row["status"]),
                "actor": str(row["actor"]),
                "permission": row["permission"],
                "request_id": row["request_id"],
                "session_id": row["session_id"],
                "reason_code": row["reason_code"],
                "evidence_json": row["evidence_json"],
                "detail": row["detail"],
            }
            if self._audit_hash(payload, previous) != row["hash"]:
                return {
                    "ok": False,
                    "checked": checked,
                    "first_bad_id": row["id"],
                    "reason": "hash",
                }
            previous = str(row["hash"])
            checked += 1
        return {
            "ok": True,
            "checked": checked,
            "first_bad_id": None,
            "reason": None,
        }

    def list_audit(
        self,
        limit: int = 50,
        event: str | None = None,
    ) -> list[dict[str, Any]]:
        self.initialize()
        limit = max(1, min(500, int(limit)))
        with self._lock, self._connect() as connection:
            if event:
                rows = connection.execute(
                    "SELECT * FROM audit_events WHERE event = ? "
                    "ORDER BY id DESC LIMIT ?",
                    (event, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM audit_events ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()

        events: list[dict[str, Any]] = []
        for row in rows:
            detail: Any = row["detail"]
            if detail:
                try:
                    detail = json.loads(detail)
                except (TypeError, ValueError):
                    pass
            evidence: Any = row["evidence_json"]
            if evidence:
                try:
                    evidence = json.loads(evidence)
                except (TypeError, ValueError):
                    pass
            events.append(
                {
                    "id": row["id"],
                    "created_at": row["created_at"],
                    "event": row["event"],
                    "action": row["action"],
                    "status": row["status"],
                    "actor": row["actor"],
                    "permission": row["permission"],
                    "request_id": row["request_id"],
                    "session_id": row["session_id"],
                    "reason_code": row["reason_code"],
                    "evidence": evidence,
                    "prev_hash": row["prev_hash"],
                    "hash": row["hash"],
                    "detail": detail,
                }
            )
        return events


    # ------------------------------------------------------------------
    # approvals
    # ------------------------------------------------------------------
    @staticmethod
    def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
        def decode(value: Any) -> Any:
            if not value:
                return None
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return value

        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "status": row["status"],
            "session_id": row["session_id"],
            "tool": row["tool"],
            "arguments": decode(row["arguments"]) or {},
            "arguments_hash": row["arguments_hash"],
            "action_hash": row["action_hash"],
            "permission": row["permission"],
            "request_id": row["request_id"],
            "question": row["question"],
            "state": decode(row["state"]),
            "result": decode(row["result"]),
            "risk": row["risk"] or "normal",
            "expires_at": row["expires_at"],
            "consumed_at": row["consumed_at"],
        }

    def create_approval(
        self,
        *,
        tool: str,
        arguments: dict[str, Any],
        permission: str | None = None,
        session_id: str | None = None,
        request_id: str | None = None,
        question: str | None = None,
        state: Any = None,
        risk: str | None = None,
        ttl_seconds: int | None = None,
    ) -> str:
        self.initialize()
        approval_id = uuid.uuid4().hex
        now = time.time()
        permission_name = str(permission or "").strip().lower()
        risk_value = str(
            risk
            or ("irreversible" if permission_name in {"act", "admin"} else "normal")
        )
        if ttl_seconds is None:
            ttl_seconds = (
                IRREVERSIBLE_APPROVAL_TTL_SECONDS
                if risk_value == "irreversible"
                else DEFAULT_APPROVAL_TTL_SECONDS
            )
        expires_at = now + max(1, int(ttl_seconds))
        arguments_digest = self.arguments_hash(arguments)
        action_digest = self.action_hash(
            tool,
            arguments_digest,
            permission,
            risk_value,
        )
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO approvals
                    (id, created_at, updated_at, status, session_id, tool,
                     arguments, arguments_hash, action_hash, permission,
                     request_id, question, state, risk, expires_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    now,
                    now,
                    session_id,
                    str(tool),
                    json.dumps(arguments, ensure_ascii=False, default=str),
                    arguments_digest,
                    action_digest,
                    permission,
                    request_id,
                    question,
                    json.dumps(state, ensure_ascii=False, default=str) if state is not None else None,
                    risk_value,
                    expires_at,
                ),
            )
        return approval_id

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE id = ?",
                (str(approval_id),),
            ).fetchone()
        return self._approval_dict(row) if row else None

    def list_approvals(
        self,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self.initialize()
        limit = max(1, min(200, int(limit)))
        with self._lock, self._connect() as connection:
            if status:
                rows = connection.execute(
                    "SELECT * FROM approvals WHERE status = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._approval_dict(row) for row in rows]

    def decide_approval(self, approval_id: str, approve: bool) -> dict[str, Any] | None:
        """Atomically move a pending approval to approved/denied.

        Returns the updated row, or ``None`` when the approval was already
        decided, expired, or never existed.  Expiry is part of the update, so
        a stale row can never win a race with the clock.
        """
        self.initialize()
        status = "approved" if approve else "denied"
        now = time.time()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE approvals SET status = ?, updated_at = ?, consumed_at = ? "
                "WHERE id = ? AND status = 'pending' "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (status, now, now, str(approval_id), now),
            )
            if not cursor.rowcount:
                row = connection.execute(
                    "SELECT status, expires_at FROM approvals WHERE id = ?",
                    (str(approval_id),),
                ).fetchone()
                if (
                    row is not None
                    and row["status"] == "pending"
                    and row["expires_at"] is not None
                    and float(row["expires_at"]) <= now
                ):
                    connection.execute(
                        "UPDATE approvals SET status = 'expired', updated_at = ? "
                        "WHERE id = ? AND status = 'pending'",
                        (now, str(approval_id)),
                    )
                return None
        return self.get_approval(approval_id)

    def complete_approval(
        self,
        approval_id: str,
        status: str,
        result: Any = None,
    ) -> None:
        self.initialize()
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE approvals SET status = ?, updated_at = ?, result = ? WHERE id = ?",
                (
                    str(status),
                    time.time(),
                    json.dumps(result, ensure_ascii=False, default=str)
                    if result is not None
                    else None,
                    str(approval_id),
                ),
            )

    def expire_approvals(
        self,
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
    ) -> int:
        self.initialize()
        now = time.time()
        cutoff = now - max(60, int(ttl_seconds))
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE approvals SET status = 'expired', updated_at = ? "
                "WHERE status = 'pending' AND ("
                "(expires_at IS NOT NULL AND expires_at <= ?) OR "
                "(expires_at IS NULL AND created_at < ?))",
                (now, now, cutoff),
            )
            return int(cursor.rowcount or 0)

    def count_approvals(self, status: str | None = "pending") -> int:
        self.initialize()
        with self._lock, self._connect() as connection:
            if status:
                row = connection.execute(
                    "SELECT COUNT(*) AS n FROM approvals WHERE status = ?",
                    (status,),
                ).fetchone()
            else:
                row = connection.execute("SELECT COUNT(*) AS n FROM approvals").fetchone()
        return int(row["n"] if row else 0)

    # ------------------------------------------------------------------
    # connectors and sources
    # ------------------------------------------------------------------
    @staticmethod
    def _connector_dict(row: sqlite3.Row) -> dict[str, Any]:
        def decode(value: Any, fallback: Any) -> Any:
            if not value:
                return fallback
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return fallback

        return {
            "id": row["id"],
            "kind": row["kind"],
            "credential_ref": row["credential_ref"],
            "scopes": decode(row["scopes"], {}),
            "capabilities": decode(row["capabilities"], {}),
            "status": row["status"],
            "error": row["error"],
            "last_sync_at": row["last_sync_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_connector_state(
        self,
        connector_id: str,
        *,
        kind: str,
        credential_ref: str | None = None,
        scopes: Any = None,
        capabilities: Any = None,
        status: str = "unknown",
        error: str | None = None,
        last_sync_at: float | None = None,
    ) -> dict[str, Any]:
        """Record a connector's declaration and last-known health.

        Only configuration and status are stored.  Credential *references* may
        appear; credential values must never reach this table.
        """
        self.initialize()
        now = time.time()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO connectors
                    (id, kind, credential_ref, scopes, capabilities, status,
                     error, last_sync_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind = excluded.kind,
                    credential_ref = COALESCE(
                        excluded.credential_ref, connectors.credential_ref
                    ),
                    scopes = CASE
                        WHEN excluded.scopes = '{}' THEN connectors.scopes
                        ELSE excluded.scopes
                    END,
                    capabilities = CASE
                        WHEN excluded.capabilities = '{}' THEN connectors.capabilities
                        ELSE excluded.capabilities
                    END,
                    status = excluded.status,
                    error = excluded.error,
                    last_sync_at = COALESCE(
                        excluded.last_sync_at, connectors.last_sync_at
                    ),
                    updated_at = excluded.updated_at
                """,
                (
                    str(connector_id),
                    str(kind),
                    credential_ref,
                    json.dumps(scopes or {}, ensure_ascii=False, default=str),
                    json.dumps(capabilities or {}, ensure_ascii=False, default=str),
                    str(status),
                    error,
                    last_sync_at,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM connectors WHERE id = ?",
                (str(connector_id),),
            ).fetchone()
        return self._connector_dict(row) if row else {}

    def get_connector_state(self, connector_id: str) -> dict[str, Any] | None:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM connectors WHERE id = ?",
                (str(connector_id),),
            ).fetchone()
        return self._connector_dict(row) if row else None

    def list_connector_states(self) -> list[dict[str, Any]]:
        self.initialize()
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM connectors ORDER BY id"
            ).fetchall()
        return [self._connector_dict(row) for row in rows]

    @staticmethod
    def _source_dict(row: sqlite3.Row) -> dict[str, Any]:
        metadata: Any = row["metadata"]
        if metadata:
            try:
                metadata = json.loads(metadata)
            except (TypeError, ValueError):
                pass
        return {
            "id": row["id"],
            "connector_id": row["connector_id"],
            "kind": row["kind"],
            "external_id": row["external_id"],
            "thread_id": row["thread_id"],
            "subject": row["subject"],
            "occurred_at": row["occurred_at"],
            "local_path": row["local_path"],
            "sensitivity": row["sensitivity"],
            "metadata": metadata,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_source(
        self,
        *,
        connector_id: str,
        kind: str,
        external_id: str | None = None,
        thread_id: str | None = None,
        subject: str | None = None,
        occurred_at: float | None = None,
        local_path: str | None = None,
        sensitivity: str = "private",
        metadata: Any = None,
    ) -> tuple[str, bool]:
        """Insert or update one external record.

        Returns ``(source_id, created)``.  Identity is
        ``(connector_id, kind, external_id)`` so a repeated poll updates the
        existing row instead of duplicating it.  A record without an external id
        cannot be deduplicated and is always inserted.
        """
        self.initialize()
        now = time.time()
        payload = json.dumps(metadata, ensure_ascii=False, default=str) if metadata else None
        with self._lock, self._connect() as connection:
            existing = None
            if external_id:
                existing = connection.execute(
                    "SELECT id FROM sources "
                    "WHERE connector_id = ? AND kind = ? AND external_id = ?",
                    (str(connector_id), str(kind), str(external_id)),
                ).fetchone()

            if existing is not None:
                source_id = str(existing["id"])
                connection.execute(
                    """
                    UPDATE sources SET
                        thread_id = COALESCE(?, thread_id),
                        subject = COALESCE(?, subject),
                        occurred_at = COALESCE(?, occurred_at),
                        local_path = COALESCE(?, local_path),
                        sensitivity = ?,
                        metadata = COALESCE(?, metadata),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        thread_id,
                        subject,
                        occurred_at,
                        local_path,
                        str(sensitivity),
                        payload,
                        now,
                        source_id,
                    ),
                )
                return source_id, False

            source_id = f"src_{uuid.uuid4().hex[:24]}"
            connection.execute(
                """
                INSERT INTO sources
                    (id, connector_id, kind, external_id, thread_id, subject,
                     occurred_at, local_path, sensitivity, metadata,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    str(connector_id),
                    str(kind),
                    external_id,
                    thread_id,
                    subject,
                    occurred_at,
                    local_path,
                    str(sensitivity),
                    payload,
                    now,
                    now,
                ),
            )
            return source_id, True

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM sources WHERE id = ?",
                (str(source_id),),
            ).fetchone()
        return self._source_dict(row) if row else None

    def list_sources(
        self,
        connector_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self.initialize()
        limit = max(1, min(500, int(limit)))
        with self._lock, self._connect() as connection:
            if connector_id:
                rows = connection.execute(
                    "SELECT * FROM sources WHERE connector_id = ? "
                    "ORDER BY COALESCE(occurred_at, created_at) DESC LIMIT ?",
                    (str(connector_id), limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM sources "
                    "ORDER BY COALESCE(occurred_at, created_at) DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._source_dict(row) for row in rows]

    def count_sources(self, connector_id: str | None = None) -> int:
        self.initialize()
        with self._lock, self._connect() as connection:
            if connector_id:
                row = connection.execute(
                    "SELECT COUNT(*) AS n FROM sources WHERE connector_id = ?",
                    (str(connector_id),),
                ).fetchone()
            else:
                row = connection.execute("SELECT COUNT(*) AS n FROM sources").fetchone()
        return int(row["n"] if row else 0)

    # ------------------------------------------------------------------
    # connector cursors (Phase 2E.1)
    # ------------------------------------------------------------------
    def get_cursor(self, connector_id: str, folder: str) -> dict[str, Any] | None:
        """Return the stored UID cursor for one folder, if any."""
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT uidvalidity, uid, updated_at FROM connector_cursors "
                "WHERE connector_id = ? AND folder = ?",
                (str(connector_id), str(folder)),
            ).fetchone()
        if row is None:
            return None
        return {
            "uidvalidity": row["uidvalidity"],
            "uid": int(row["uid"] or 0),
            "updated_at": row["updated_at"],
        }

    def set_cursor(
        self,
        connector_id: str,
        folder: str,
        *,
        uidvalidity: int | None,
        uid: int,
    ) -> None:
        """Commit a folder cursor.

        Committing after a folder finishes is what makes a sync resumable: a
        crash re-reads at most the folder in flight, and re-reading is safe
        because sources are idempotent by external id (PRD 14.2).
        """
        self.initialize()
        now = time.time()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO connector_cursors
                    (connector_id, folder, uidvalidity, uid, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(connector_id, folder) DO UPDATE SET
                    uidvalidity = excluded.uidvalidity,
                    uid = excluded.uid,
                    updated_at = excluded.updated_at
                """,
                (str(connector_id), str(folder), uidvalidity, int(uid), now),
            )

    # ------------------------------------------------------------------
    # cached mail
    # ------------------------------------------------------------------
    @staticmethod
    def _mail_dict(row: sqlite3.Row, *, with_body: bool = False) -> dict[str, Any]:
        def decode(value: Any, fallback: Any) -> Any:
            if not value:
                return fallback
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return fallback

        payload = {
            "id": row["id"],
            "source_id": row["source_id"],
            "connector_id": row["connector_id"],
            "external_id": row["external_id"],
            "thread_id": row["thread_id"],
            "folder": row["folder"],
            "uid": row["uid"],
            "from_addr": row["from_addr"],
            "to_addrs": decode(row["to_addrs"], []),
            "subject": row["subject"],
            "occurred_at": row["occurred_at"],
            "body_hash": row["body_hash"],
            "body_chars": row["body_chars"],
            "attachments": decode(row["attachments"], []),
            "attachment_count": row["attachment_count"],
            "sensitivity": row["sensitivity"],
            "cached_at": row["cached_at"],
            "purged_at": row["purged_at"],
        }
        if with_body:
            payload["body_cipher"] = row["body_cipher"]
        return payload

    def store_mail_message(
        self,
        *,
        source_id: str,
        connector_id: str,
        external_id: str,
        body_cipher: bytes,
        body_hash: str,
        thread_id: str | None = None,
        folder: str | None = None,
        uid: int | None = None,
        from_addr: str | None = None,
        to_addrs: Any = None,
        subject: str | None = None,
        occurred_at: float | None = None,
        body_chars: int = 0,
        attachments: Any = None,
        sensitivity: str = "private",
    ) -> tuple[str, bool]:
        """Insert or update one cached message.

        Identity is ``(connector_id, external_id)``, so a re-sync after a crash
        overwrites the same row rather than growing the cache.
        """
        self.initialize()
        now = time.time()
        attachments_json = (
            json.dumps(attachments, ensure_ascii=False, default=str) if attachments else None
        )
        to_json = json.dumps(to_addrs or [], ensure_ascii=False, default=str)
        with self._lock, self._connect() as connection:
            existing = connection.execute(
                "SELECT id FROM mail_messages WHERE connector_id = ? AND external_id = ?",
                (str(connector_id), str(external_id)),
            ).fetchone()
            if existing is not None:
                message_id = str(existing["id"])
                connection.execute(
                    """
                    UPDATE mail_messages SET
                        source_id = ?,
                        thread_id = COALESCE(?, thread_id),
                        folder = COALESCE(?, folder),
                        uid = COALESCE(?, uid),
                        from_addr = COALESCE(?, from_addr),
                        to_addrs = ?,
                        subject = COALESCE(?, subject),
                        occurred_at = COALESCE(?, occurred_at),
                        body_cipher = ?,
                        body_hash = ?,
                        body_chars = ?,
                        attachments = COALESCE(?, attachments),
                        attachment_count = ?,
                        sensitivity = ?,
                        cached_at = ?,
                        purged_at = NULL
                    WHERE id = ?
                    """,
                    (
                        str(source_id),
                        thread_id,
                        folder,
                        uid,
                        from_addr,
                        to_json,
                        subject,
                        occurred_at,
                        sqlite3.Binary(bytes(body_cipher)),
                        str(body_hash),
                        int(body_chars),
                        attachments_json,
                        len(attachments or []),
                        str(sensitivity),
                        now,
                        message_id,
                    ),
                )
                return message_id, False

            message_id = f"msg_{uuid.uuid4().hex[:24]}"
            connection.execute(
                """
                INSERT INTO mail_messages
                    (id, source_id, connector_id, external_id, thread_id, folder,
                     uid, from_addr, to_addrs, subject, occurred_at, body_cipher,
                     body_hash, body_chars, attachments, attachment_count,
                     sensitivity, cached_at, purged_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    message_id,
                    str(source_id),
                    str(connector_id),
                    str(external_id),
                    thread_id,
                    folder,
                    uid,
                    from_addr,
                    to_json,
                    subject,
                    occurred_at,
                    sqlite3.Binary(bytes(body_cipher)),
                    str(body_hash),
                    int(body_chars),
                    attachments_json,
                    len(attachments or []),
                    str(sensitivity),
                    now,
                ),
            )
            return message_id, True

    def get_mail_message(self, message_id: str, *, with_body: bool = True) -> dict[str, Any] | None:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM mail_messages WHERE id = ?",
                (str(message_id),),
            ).fetchone()
        return self._mail_dict(row, with_body=with_body) if row else None

    def find_mail_message(self, external_id: str) -> dict[str, Any] | None:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM mail_messages WHERE external_id = ?",
                (str(external_id),),
            ).fetchone()
        return self._mail_dict(row, with_body=True) if row else None

    def list_mail_messages(
        self,
        *,
        connector_id: str | None = None,
        thread_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self.initialize()
        limit = max(1, min(500, int(limit)))
        clauses: list[str] = []
        values: list[Any] = []
        if connector_id:
            clauses.append("connector_id = ?")
            values.append(str(connector_id))
        if thread_id:
            clauses.append("thread_id = ?")
            values.append(str(thread_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(limit)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM mail_messages {where} "
                "ORDER BY COALESCE(occurred_at, cached_at) DESC LIMIT ?",
                tuple(values),
            ).fetchall()
        return [self._mail_dict(row) for row in rows]

    def list_mail_threads(
        self,
        *,
        connector_id: str | None = "gmail",
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        """Group cached mail by thread, newest first."""
        self.initialize()
        limit = max(1, min(200, int(limit)))
        clause = "WHERE connector_id = ?" if connector_id else ""
        values: tuple[Any, ...] = (str(connector_id), limit) if connector_id else (limit,)
        with self._lock, self._connect() as connection:
            try:
                rows = connection.execute(
                    f"""
                    SELECT thread_id,
                           COUNT(*) AS messages,
                           MAX(COALESCE(occurred_at, cached_at)) AS last_at,
                           MIN(COALESCE(occurred_at, cached_at)) AS first_at,
                           MAX(subject) AS subject,
                           MAX(sensitivity) AS sensitivity
                    FROM mail_messages
                    {clause}
                    GROUP BY COALESCE(thread_id, external_id)
                    ORDER BY last_at DESC
                    LIMIT ?
                    """,
                    values,
                ).fetchall()
            except sqlite3.OperationalError:  # pragma: no cover - defensive
                return []
        return [
            {
                "thread_id": row["thread_id"],
                "messages": int(row["messages"] or 0),
                "last_at": row["last_at"],
                "first_at": row["first_at"],
                "subject": row["subject"],
                "sensitivity": row["sensitivity"] or "private",
            }
            for row in rows
        ]

    def purge_mail(self, *, older_than: float | None = None) -> int:
        """Delete cached messages, or only those cached before ``older_than``.

        FR-P7 requires a purge that completes inside a minute.  A delete is the
        whole operation: the ciphertext is the row.
        """
        self.initialize()
        with self._lock, self._connect() as connection:
            if older_than is None:
                cursor = connection.execute("DELETE FROM mail_messages")
            else:
                cursor = connection.execute(
                    "DELETE FROM mail_messages WHERE cached_at < ?",
                    (float(older_than),),
                )
            return int(cursor.rowcount or 0)

    def mail_stats(self) -> dict[str, Any]:
        self.initialize()
        with self._lock, self._connect() as connection:
            messages = connection.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(attachment_count), 0) AS a "
                "FROM mail_messages"
            ).fetchone()
            threads = connection.execute(
                "SELECT COUNT(DISTINCT COALESCE(thread_id, external_id)) AS n "
                "FROM mail_messages"
            ).fetchone()
            sources = connection.execute(
                "SELECT COUNT(*) AS n FROM sources WHERE connector_id = 'gmail'"
            ).fetchone()
            latest = connection.execute(
                "SELECT MAX(COALESCE(occurred_at, cached_at)) AS at FROM mail_messages"
            ).fetchone()
        return {
            "messages": int(messages["n"] if messages else 0),
            "attachments": int(messages["a"] if messages else 0),
            "threads": int(threads["n"] if threads else 0),
            "sources": int(sources["n"] if sources else 0),
            "last_at": latest["at"] if latest else None,
        }

    # ------------------------------------------------------------------
    # proposals (Phase 2E.1)
    # ------------------------------------------------------------------
    @staticmethod
    def _proposal_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "kind": row["kind"],
            "title": row["title"],
            "detail": row["detail"],
            "person": row["person"],
            "due_at": row["due_at"],
            "confidence": row["confidence"],
            "sensitivity": row["sensitivity"],
            "status": row["status"],
            "source_id": row["source_id"],
            "connector_id": row["connector_id"],
            "origin": row["origin"],
            "decided_at": row["decided_at"],
        }

    def upsert_proposal(
        self,
        *,
        kind: str,
        title: str,
        detail: str = "",
        person: str | None = None,
        due_at: float | None = None,
        confidence: float = 0.5,
        sensitivity: str = "private",
        source_id: str | None = None,
        connector_id: str | None = None,
        origin: str = "manual",
        fingerprint: str | None = None,
    ) -> tuple[str, bool]:
        """Insert a proposal, or refresh an identical open one.

        A decided proposal (confirmed or rejected) is never resurrected by a
        later sync: the owner's decision outlives the mailbox.
        """
        self.initialize()
        now = time.time()
        with self._lock, self._connect() as connection:
            if fingerprint:
                existing = connection.execute(
                    "SELECT * FROM proposals WHERE fingerprint = ?",
                    (str(fingerprint),),
                ).fetchone()
                if existing is not None:
                    proposal_id = str(existing["id"])
                    if existing["status"] == "proposed":
                        connection.execute(
                            """
                            UPDATE proposals SET
                                title = ?, detail = ?, person = COALESCE(?, person),
                                due_at = COALESCE(?, due_at), confidence = ?,
                                sensitivity = ?, source_id = COALESCE(?, source_id),
                                updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                str(title),
                                str(detail),
                                person,
                                due_at,
                                float(confidence),
                                str(sensitivity),
                                source_id,
                                now,
                                proposal_id,
                            ),
                        )
                    return proposal_id, False

            proposal_id = f"prop_{uuid.uuid4().hex[:24]}"
            connection.execute(
                """
                INSERT INTO proposals
                    (id, created_at, updated_at, kind, title, detail, person,
                     due_at, confidence, sensitivity, status, source_id,
                     connector_id, origin, fingerprint, decided_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?, ?, NULL)
                """,
                (
                    proposal_id,
                    now,
                    now,
                    str(kind),
                    str(title)[:400],
                    str(detail or "")[:2000],
                    person,
                    due_at,
                    float(confidence),
                    str(sensitivity),
                    source_id,
                    connector_id,
                    str(origin),
                    fingerprint,
                ),
            )
            return proposal_id, True

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        self.initialize()
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM proposals WHERE id = ?",
                (str(proposal_id),),
            ).fetchone()
        return self._proposal_dict(row) if row else None

    def list_proposals(
        self,
        *,
        status: str | None = "proposed",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self.initialize()
        limit = max(1, min(500, int(limit)))
        with self._lock, self._connect() as connection:
            if status:
                rows = connection.execute(
                    "SELECT * FROM proposals WHERE status = ? "
                    "ORDER BY confidence DESC, created_at DESC LIMIT ?",
                    (str(status), limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM proposals ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._proposal_dict(row) for row in rows]

    def decide_proposal(self, proposal_id: str, *, status: str) -> dict[str, Any] | None:
        """Move a proposal to ``confirmed`` or ``rejected``, once."""
        if status not in {"confirmed", "rejected"}:
            raise ValueError("A proposal decision must be 'confirmed' or 'rejected'.")
        self.initialize()
        now = time.time()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE proposals SET status = ?, decided_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'proposed'",
                (str(status), now, now, str(proposal_id)),
            )
            if not cursor.rowcount:
                return self.get_proposal(proposal_id)
            row = connection.execute(
                "SELECT * FROM proposals WHERE id = ?",
                (str(proposal_id),),
            ).fetchone()
        return self._proposal_dict(row) if row else None

    def count_proposals(self, status: str | None = "proposed") -> int:
        self.initialize()
        with self._lock, self._connect() as connection:
            if status:
                row = connection.execute(
                    "SELECT COUNT(*) AS n FROM proposals WHERE status = ?",
                    (str(status),),
                ).fetchone()
            else:
                row = connection.execute("SELECT COUNT(*) AS n FROM proposals").fetchone()
        return int(row["n"] if row else 0)


class SQLiteSessionStore:
    """Session backend backed by :class:`Database`.

    It mirrors ``ashra.sessions.SessionStore`` so ``ChatService`` does not need
    to know whether history lives in memory or on disk.
    """

    def __init__(
        self,
        database: Database,
        max_messages: int = DEFAULT_MAX_MESSAGES,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        self.database = database
        self.max_messages = max(2, int(max_messages))
        self.ttl_seconds = max(60, int(ttl_seconds))

    def ensure(self, session_id: str | None = None) -> str:
        self.database.prune_sessions(self.ttl_seconds)
        return self.database.ensure_session(session_id)

    def history(self, session_id: str) -> list[dict[str, str]]:
        return self.database.history(session_id, limit=self.max_messages)

    def append_exchange(self, session_id: str, user: str, assistant: str) -> None:
        self.database.append_exchange(
            session_id,
            user,
            assistant,
            max_messages=self.max_messages,
        )
