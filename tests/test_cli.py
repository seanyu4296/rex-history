from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from rex_history.cli import main
from rex_history.models import AgentInfo, PaneSnapshot, ServerSnapshot, SessionSnapshot, TabSnapshot
from rex_history.store import HistoryStore


class TestCLI(unittest.TestCase):
    def test_list_session_tab_pane_status_preview_and_rex_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "history.db"
            store = HistoryStore(db_path)
            pane = PaneSnapshot(
                block_id="block:01a20000-0000-7000-8000-00000000abcd",
                window_id="window:01a20000-0000-7000-8000-000000001234",
                session_id="session:sp",
                session_label="personal",
                window_label="reader-app",
                label="ui",
                cwd=tmp,
                agent=AgentInfo(
                    kind="agy",
                    session_id="bbbbbbbb-2222-4222-8222-222222222222",
                    resume_cmd="agy --conversation=bbbbbbbb-2222-4222-8222-222222222222",
                    topic="simplify ui",
                ),
            )
            store.record_snapshot(
                ServerSnapshot(
                    captured_at="2026-12-29T01:00:00Z",
                    sessions=[
                        SessionSnapshot(
                            session_id="session:sp",
                            label="personal",
                            tabs=[
                                TabSnapshot(
                                    window_id=pane.window_id,
                                    session_id="session:sp",
                                    session_label="personal",
                                    label="reader-app",
                                    tiled_layout={"block_id": pane.block_id},
                                    panes=[pane],
                                )
                            ],
                        )
                    ],
                )
            )

            for kind, expected_key, expected_val in (
                ("session", "label", "personal"),
                ("tab", "label", "reader-app"),
                ("pane", "label", "ui"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = main(["--db", str(db_path), "list", kind, "--no-refresh", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertEqual(len(data), 1)
                self.assertEqual(data[0][expected_key], expected_val)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--db", str(db_path), "status", "--json"])
            self.assertEqual(rc, 0)
            stats = json.loads(buf.getvalue())
            self.assertEqual(stats["live_sessions"], 1)
            self.assertEqual(stats["live_tabs"], 1)
            self.assertEqual(stats["snapshots"], 1)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--db", str(db_path), "_preview", "session", "personal"])
            self.assertEqual(rc, 0)
            self.assertIn("reader-app", buf.getvalue())

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--db", str(db_path), "_preview", "tab", "00001234"])
            self.assertEqual(rc, 0)
            self.assertIn("agy --conversation=bbbbbbbb-2222-4222-8222-222222222222", buf.getvalue())

            # Verify native Rex UI TSV item output
            for kind in ("session", "tab", "pane"):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = main(["--db", str(db_path), "_rex-items", kind, "--no-refresh"])
                self.assertEqual(rc, 0)
                cols = buf.getvalue().strip().split("\t")
                self.assertEqual(len(cols), 5)


if __name__ == "__main__":
    unittest.main()
