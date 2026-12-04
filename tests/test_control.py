from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from ashra.control import (
    is_paused,
    main,
    pause_path,
    read_pause,
    set_pause,
)
from ashra.db import Database


class ControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def run_cli(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = main([*args, "--base", str(self.base)])
        return code, output.getvalue()

    def test_pause_round_trip_writes_a_json_flag(self) -> None:
        state = set_pause(self.base, paused=True, reason="maintenance")
        self.assertTrue(state["paused"])
        self.assertTrue(pause_path(self.base).is_file())
        stored = json.loads(pause_path(self.base).read_text(encoding="utf-8"))
        self.assertEqual(stored["reason"], "maintenance")
        self.assertIsNotNone(stored["paused_at"])
        self.assertTrue(is_paused(self.base))

    def test_resume_requires_a_reason(self) -> None:
        set_pause(self.base, paused=True, reason="maintenance")
        code, output = self.run_cli("resume")
        self.assertEqual(code, 2)
        self.assertIn("requires --reason", output)
        self.assertTrue(is_paused(self.base))

    def test_resume_with_a_reason_clears_the_flag(self) -> None:
        set_pause(self.base, paused=True, reason="maintenance")
        code, output = self.run_cli("resume", "--reason", "done")
        self.assertEqual(code, 0)
        self.assertIn("running", output)
        self.assertFalse(is_paused(self.base))
        self.assertIsNone(read_pause(self.base))

    def test_malformed_flag_fails_closed(self) -> None:
        path = pause_path(self.base)
        path.parent.mkdir(parents=True)
        path.write_text("not json", encoding="utf-8")
        state = read_pause(self.base)
        self.assertIsNotNone(state)
        self.assertTrue(state["paused"])
        self.assertEqual(state["reason"], "not json")

    def test_status_reports_running_then_paused(self) -> None:
        code, output = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("running", output)

        self.run_cli("pause", "--reason", "drill")
        code, output = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("paused", output)
        self.assertIn("drill", output)

    def test_verify_audit_cli_detects_a_tampered_row(self) -> None:
        database = Database(self.base / "data" / "ashra.db")
        event_id = database.record_audit("chat", "ask", detail={"nodes": [1]})

        code, output = self.run_cli("verify-audit")
        self.assertEqual(code, 0)
        self.assertIn("ok", output)

        connection = sqlite3.connect(str(database.path))
        try:
            connection.execute(
                "UPDATE audit_events SET action = 'tampered' WHERE id = ?",
                (event_id,),
            )
            connection.commit()
        finally:
            connection.close()

        code, output = self.run_cli("verify-audit")
        self.assertEqual(code, 1)
        self.assertIn("broken", output)
        self.assertIn(str(event_id), output)

    def test_pause_is_audited_when_a_database_exists(self) -> None:
        database = Database(self.base / "data" / "ashra.db")
        database.initialize()

        self.run_cli("pause", "--reason", "drill")
        self.run_cli("resume", "--reason", "drill complete")

        events = database.list_audit(event="autonomy", limit=10)
        self.assertEqual({item["action"] for item in events}, {"pause", "resume"})
        self.assertTrue(all(item["hash"] for item in events))

    def test_pause_works_when_the_database_is_unavailable(self) -> None:
        blocked = self.base / "data" / "ashra.db"
        blocked.mkdir(parents=True)

        code, output = self.run_cli("pause", "--reason", "drill")
        self.assertEqual(code, 0)
        self.assertIn("paused", output)
        self.assertTrue(is_paused(self.base))


if __name__ == "__main__":
    unittest.main()
