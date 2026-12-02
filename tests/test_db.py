from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from ashra.db import Database, SQLiteSessionStore


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database(Path(self.tmp.name) / "data" / "ashra.db")
        self.db.initialize()

    def test_schema_is_idempotent(self) -> None:
        self.db.initialize()
        self.db.initialize()
        self.assertEqual(self.db.count_sessions(), 0)

    def test_session_round_trip(self) -> None:
        session_id = self.db.ensure_session()
        self.db.append_exchange(session_id, "hello", "good evening")

        history = self.db.history(session_id)
        self.assertEqual(
            history,
            [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "good evening"},
            ],
        )
        self.assertEqual(self.db.count_sessions(), 1)
        self.assertEqual(self.db.count_messages(), 2)

    def test_existing_session_id_is_reused(self) -> None:
        self.assertEqual(
            self.db.ensure_session("session-12345678"),
            "session-12345678",
        )
        self.assertEqual(
            self.db.ensure_session("session-12345678"),
            "session-12345678",
        )

    def test_invalid_session_id_gets_a_new_one(self) -> None:
        session_id = self.db.ensure_session("short")
        self.assertNotEqual(session_id, "short")
        self.assertGreaterEqual(len(session_id), 8)

    def test_history_is_trimmed_to_the_limit(self) -> None:
        session_id = self.db.ensure_session()
        for index in range(3):
            self.db.append_exchange(
                session_id,
                f"question {index}",
                f"answer {index}",
                max_messages=4,
            )

        history = self.db.history(session_id, limit=4)
        self.assertEqual(len(history), 4)
        self.assertEqual(history[0]["content"], "question 1")
        self.assertEqual(history[-1]["content"], "answer 2")

    def test_pruning_removes_stale_sessions_and_messages(self) -> None:
        session_id = self.db.ensure_session()
        self.db.append_exchange(session_id, "hello", "hi")

        with self.db._connect() as connection:
            connection.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (time.time() - 10_000, session_id),
            )

        removed = self.db.prune_sessions(ttl_seconds=60)
        self.assertEqual(removed, 1)
        self.assertEqual(self.db.count_sessions(), 0)
        self.assertEqual(self.db.count_messages(), 0)

    def test_audit_round_trip(self) -> None:
        event_id = self.db.record_audit(
            "chat",
            "ask",
            status="ok",
            request_id="req-1",
            session_id="session-12345678",
            detail={"nodes": [1, 2]},
        )
        self.assertGreater(event_id, 0)

        events = self.db.list_audit()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "chat")
        self.assertEqual(events[0]["detail"], {"nodes": [1, 2]})

    def test_audit_can_be_filtered(self) -> None:
        self.db.record_audit("chat", "ask")
        self.db.record_audit("tool", "fs_read")

        events = self.db.list_audit(event="tool")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "fs_read")

    def test_sqlite_session_store_matches_the_protocol(self) -> None:
        store = SQLiteSessionStore(self.db, max_messages=4)
        session_id = store.ensure()
        store.append_exchange(session_id, "hello", "hi")

        self.assertEqual(
            store.history(session_id),
            [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
            ],
        )
        store.max_messages = 2
        self.assertEqual(len(store.history(session_id)), 2)

    # ------------------------------------------------------------------
    # connectors and sources (schema v6)
    # ------------------------------------------------------------------
    def test_schema_reports_current_version(self) -> None:
        connection = sqlite3.connect(str(self.db.path))
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(version, 7)

    def test_source_upsert_is_idempotent_by_external_id(self) -> None:
        source_id, created = self.db.upsert_source(
            connector_id="gmail",
            kind="email",
            external_id="uid-1",
            subject="First subject",
        )
        self.assertTrue(created)
        self.assertTrue(source_id.startswith("src_"))

        same_id, created_again = self.db.upsert_source(
            connector_id="gmail",
            kind="email",
            external_id="uid-1",
            subject="Edited subject",
        )
        self.assertFalse(created_again)
        self.assertEqual(same_id, source_id)
        self.assertEqual(self.db.count_sources("gmail"), 1)
        self.assertEqual(self.db.get_source(source_id)["subject"], "Edited subject")

    def test_sources_without_an_external_id_are_not_merged(self) -> None:
        first, _ = self.db.upsert_source(connector_id="files", kind="file")
        second, _ = self.db.upsert_source(connector_id="files", kind="file")
        self.assertNotEqual(first, second)
        self.assertEqual(self.db.count_sources("files"), 2)

    def test_equal_external_ids_stay_separate_across_connectors(self) -> None:
        self.db.upsert_source(connector_id="gmail", kind="email", external_id="1")
        self.db.upsert_source(connector_id="gcal", kind="event", external_id="1")
        self.assertEqual(self.db.count_sources(), 2)

    def test_connector_state_round_trip(self) -> None:
        self.db.upsert_connector_state(
            "gmail",
            kind="gmail",
            credential_ref="ashra/gmail",
            scopes={"folders": ["INBOX"]},
            capabilities={"read": True, "write": False},
            status="ready",
            last_sync_at=123.0,
        )
        again = self.db.upsert_connector_state("gmail", kind="gmail", status="error", error="boom")

        self.assertEqual(again["credential_ref"], "ashra/gmail")
        self.assertEqual(again["scopes"], {"folders": ["INBOX"]})
        self.assertEqual(again["status"], "error")
        self.assertEqual(again["error"], "boom")
        # A later error does not erase the last successful sync.
        self.assertEqual(again["last_sync_at"], 123.0)
        self.assertEqual(len(self.db.list_connector_states()), 1)

    def test_legacy_sensitivity_values_migrate_forward(self) -> None:
        path = Path(self.tmp.name) / "legacy" / "ashra.db"
        Database(path).initialize()

        connection = sqlite3.connect(str(path))
        try:
            connection.execute(
                "INSERT INTO memories (id, created_at, updated_at, last_seen_at, "
                "kind, content, normalized, sensitivity, status) "
                "VALUES ('m1', 0, 0, 0, 'fact', 'legacy row', 'legacy row', "
                "'normal', 'confirmed')"
            )
            connection.execute(
                "INSERT INTO memories (id, created_at, updated_at, last_seen_at, "
                "kind, content, normalized, sensitivity, status) "
                "VALUES ('m2', 0, 0, 0, 'fact', 'private row', 'private row', "
                "'private', 'confirmed')"
            )
            connection.execute("PRAGMA user_version = 3")
            connection.commit()
        finally:
            connection.close()

        Database(path).initialize()

        connection = sqlite3.connect(str(path))
        try:
            rows = dict(connection.execute("SELECT id, sensitivity FROM memories"))
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(rows, {"m1": "internal", "m2": "private"})
        self.assertEqual(version, 7)

    def test_v5_approvals_get_an_arguments_hash_on_open(self) -> None:
        approval_id = self.db.create_approval(
            tool="vault_remember",
            arguments={"text": "hello"},
        )
        connection = sqlite3.connect(str(self.db.path))
        try:
            connection.execute("ALTER TABLE approvals DROP COLUMN arguments_hash")
            connection.execute("PRAGMA user_version = 5")
            connection.commit()
        finally:
            connection.close()

        reopened = Database(self.db.path)
        reopened.initialize()

        row = reopened.get_approval(approval_id)
        self.assertEqual(
            row["arguments_hash"],
            Database.arguments_hash({"text": "hello"}),
        )
        connection = sqlite3.connect(str(self.db.path))
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(version, 7)

    # ------------------------------------------------------------------
    # audit integrity (OBS-04) and redaction (F-15)
    # ------------------------------------------------------------------
    def test_audit_chain_verifies_and_detects_tampering(self) -> None:
        first = self.db.record_audit("chat", "ask", detail={"nodes": [1]})
        second = self.db.record_audit("tool", "fs_read", request_id="req-2")

        result = self.db.verify_audit_chain()
        self.assertTrue(result["ok"])
        self.assertEqual(result["checked"], 2)

        connection = sqlite3.connect(str(self.db.path))
        try:
            connection.execute(
                "UPDATE audit_events SET detail = ? WHERE id = ?",
                ('{"nodes": [9]}', second),
            )
            connection.commit()
        finally:
            connection.close()

        broken = self.db.verify_audit_chain()
        self.assertFalse(broken["ok"])
        self.assertEqual(broken["first_bad_id"], second)
        self.assertEqual(broken["reason"], "hash")
        self.assertGreater(second, first)

    def test_audit_redacts_secrets_and_caps_previews(self) -> None:
        self.db.record_audit(
            "tool",
            "fs_read",
            detail={
                "api_key": "sk-live-should-not-land",
                "nested": {"password": "hunter2", "note": "keep me"},
                "body": "x" * 5000,
            },
        )

        event = self.db.list_audit()[0]
        self.assertEqual(event["detail"]["api_key"], "[redacted]")
        self.assertEqual(event["detail"]["nested"]["password"], "[redacted]")
        self.assertEqual(event["detail"]["nested"]["note"], "keep me")
        self.assertEqual(len(event["detail"]["body"]), 2001)
        self.assertTrue(event["detail"]["body"].endswith("…"))
        self.assertTrue(event["hash"])
        self.assertTrue(event["prev_hash"])

    def test_audit_chain_backfills_a_v6_database(self) -> None:
        self.db.record_audit("chat", "ask")
        connection = sqlite3.connect(str(self.db.path))
        try:
            connection.execute(
                "UPDATE audit_events SET prev_hash = NULL, hash = NULL"
            )
            connection.execute("PRAGMA user_version = 6")
            connection.commit()
        finally:
            connection.close()

        reopened = Database(self.db.path)
        reopened.initialize()

        result = reopened.verify_audit_chain()
        self.assertTrue(result["ok"])
        self.assertEqual(result["checked"], 1)

    def test_migration_writes_a_backup_and_checks_integrity(self) -> None:
        self.db.record_audit("chat", "ask")
        connection = sqlite3.connect(str(self.db.path))
        try:
            connection.execute("PRAGMA user_version = 6")
            connection.commit()
        finally:
            connection.close()

        reopened = Database(self.db.path)
        reopened.initialize()

        backups = list((self.db.path.parent / "backups").glob("ashra-v6-*.db"))
        self.assertEqual(len(backups), 1)
        self.assertGreater(backups[0].stat().st_size, 0)
        self.assertEqual(reopened.verify_audit_chain()["checked"], 1)

    def test_two_writers_extend_one_chain(self) -> None:
        other = Database(self.db.path)
        other.initialize()

        def write(database: Database, label: str) -> None:
            for index in range(5):
                database.record_audit(
                    "chat",
                    "ask",
                    detail={"writer": label, "index": index},
                )

        threads = [
            threading.Thread(target=write, args=(self.db, "a")),
            threading.Thread(target=write, args=(other, "b")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        result = self.db.verify_audit_chain()
        self.assertTrue(result["ok"])
        self.assertEqual(result["checked"], 10)

    def test_migration_refuses_a_newer_schema(self) -> None:
        connection = sqlite3.connect(str(self.db.path))
        try:
            connection.execute("PRAGMA user_version = 8")
            connection.commit()
        finally:
            connection.close()

        with self.assertRaises(RuntimeError):
            Database(self.db.path).initialize()

    # ------------------------------------------------------------------
    # approval expiry (POL-04)
    # ------------------------------------------------------------------
    def test_expired_approval_cannot_be_decided(self) -> None:
        approval_id = self.db.create_approval(
            tool="vault_remember",
            arguments={"text": "hello"},
        )
        connection = sqlite3.connect(str(self.db.path))
        try:
            connection.execute(
                "UPDATE approvals SET expires_at = ? WHERE id = ?",
                (time.time() - 1, approval_id),
            )
            connection.commit()
        finally:
            connection.close()

        self.assertIsNone(self.db.decide_approval(approval_id, approve=True))
        self.assertEqual(self.db.get_approval(approval_id)["status"], "expired")
        self.assertEqual(self.db.count_approvals(status="pending"), 0)

    def test_irreversible_approval_gets_a_shorter_expiry(self) -> None:
        approval_id = self.db.create_approval(
            tool="run_shell",
            arguments={},
            permission="admin",
        )
        row = self.db.get_approval(approval_id)
        self.assertEqual(row["risk"], "irreversible")
        self.assertLessEqual(
            row["expires_at"] - row["created_at"],
            5 * 60 + 1,
        )

    def test_consumed_approval_records_when_it_was_spent(self) -> None:
        approval_id = self.db.create_approval(
            tool="vault_remember",
            arguments={"text": "hello"},
        )
        decided = self.db.decide_approval(approval_id, approve=True)
        self.assertIsNotNone(decided)
        self.assertIsNotNone(decided["consumed_at"])
        self.assertGreaterEqual(decided["consumed_at"], decided["created_at"])


if __name__ == "__main__":
    unittest.main()
