from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rex_history.models import AgentInfo, PaneSnapshot, ServerSnapshot, SessionSnapshot, TabSnapshot
from rex_history.restore import restore_session, restore_session_snapshot, restore_tab
from rex_history.store import HistoryStore


class FakeRexClient:
    def __init__(self, live_sessions: Optional[List[Dict[str, Any]]] = None) -> None:
        self.live_sessions = live_sessions or []
        self.calls: List[Tuple[str, Any]] = []
        self._counter = 0

    def _next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}:new-{self._counter}"

    def list_sessions(self) -> List[Dict[str, Any]]:
        return [{"session_id": s["session_id"], "label": s["label"]} for s in self.live_sessions]

    def inspect_session(self, session_id: str) -> Dict[str, Any]:
        for s in self.live_sessions:
            if s["session_id"] == session_id:
                return s
        raise RuntimeError("not found")

    def new_session(self, label: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        sid = self._next_id("session")
        wid = self._next_id("window")
        self.calls.append(("new_session", (label, cwd)))
        self.live_sessions.append({"session_id": sid, "label": label, "windows": []})
        return {"session_id": sid, "window_id": wid}

    def new_window(self, session_id: str, label: str, *, cwd: Optional[str] = None, focus: bool = True) -> Dict[str, Any]:
        wid = self._next_id("window")
        bid = self._next_id("block")
        self.calls.append(("new_window", (session_id, label, cwd, focus)))
        return {"window_id": wid, "block_ids": [bid]}

    def split_block(
        self,
        session_id: str,
        anchor_block_id: str,
        *,
        direction: str = "right",
        ratio_pct: int = 50,
        cwd: Optional[str] = None,
        label: Optional[str] = None,
        focus: bool = False,
    ) -> Dict[str, Any]:
        bid = self._next_id("block")
        self.calls.append(("split_block", (anchor_block_id, direction, ratio_pct, cwd, label)))
        return {"block_ids": [bid]}

    def set_block_label(self, session_id: str, block_id: str, label: str) -> None:
        self.calls.append(("set_block_label", (block_id, label)))

    def send_command(self, session_id: str, block_id: str, command: str) -> None:
        self.calls.append(("send_command", (block_id, command)))

    def focus_window(self, session_id: str, window_id: str) -> None:
        self.calls.append(("focus_window", (session_id, window_id)))

    def focus_block(self, session_id: str, block_id: str) -> None:
        self.calls.append(("focus_block", (session_id, block_id)))

    def select_session_in_app(self, session_id: str) -> bool:
        self.calls.append(("select_session_in_app", session_id))
        return True

    def close_window(self, session_id: str, window_id: str) -> None:
        self.calls.append(("close_window", (session_id, window_id)))


class TestRestore(unittest.TestCase):
    def test_restore_nested_3pane_tab_and_duplicate_agent_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")

            live_pane = PaneSnapshot(
                block_id="block:live-1",
                window_id="window:live-win",
                session_id="session:sp",
                session_label="side-projects",
                window_label="active-tab",
                label="dup",
                cwd=tmp,
                agent=AgentInfo(kind="agy", session_id="live-dup-id", resume_cmd="agy --conversation=live-dup-id"),
            )
            store.record_snapshot(
                ServerSnapshot(
                    captured_at="2026-12-29T02:00:00Z",
                    sessions=[
                        SessionSnapshot(
                            session_id="session:sp",
                            label="side-projects",
                            tabs=[
                                TabSnapshot(
                                    window_id="window:live-win",
                                    session_id="session:sp",
                                    session_label="side-projects",
                                    label="active-tab",
                                    panes=[live_pane],
                                )
                            ],
                        )
                    ],
                )
            )

            p1 = PaneSnapshot("block:old-1", "window:old-tab", "session:sp", "side-projects", "bible-app", "note", cwd=tmp,
                              agent=AgentInfo(kind="agy", session_id="live-dup-id", resume_cmd="agy --conversation=live-dup-id"))
            p2 = PaneSnapshot("block:old-2", "window:old-tab", "session:sp", "side-projects", "bible-app", "sync", cwd=tmp,
                              agent=AgentInfo(kind="codex", session_id="codex-fresh-1", resume_cmd="codex resume codex-fresh-1"))
            p3 = PaneSnapshot("block:old-3", "window:old-tab", "session:sp", "side-projects", "bible-app", "ui", cwd=tmp)
            tab = TabSnapshot(
                window_id="window:old-tab",
                session_id="session:sp",
                session_label="side-projects",
                label="bible-app",
                focused_block_id="block:old-3",
                tiled_layout={
                    "split": {
                        "direction": "horizontal",
                        "ratio": 0.30,
                        "before": {"block_id": "block:old-1"},
                        "after": {
                            "split": {
                                "direction": "vertical",
                                "ratio": 0.40,
                                "before": {"block_id": "block:old-2"},
                                "after": {"block_id": "block:old-3"},
                            }
                        },
                    }
                },
                panes=[p1, p2, p3],
            )
            tab_row = {
                "window_id": tab.window_id,
                "session_id": tab.session_id,
                "session_label": tab.session_label,
                "label": tab.label,
                "layout_json": json.dumps(tab.to_dict()),
            }

            fake = FakeRexClient(
                live_sessions=[{"session_id": "session:sp", "label": "side-projects", "windows": []}]
            )
            res = restore_tab(tab_row, client=fake, store=store, resume_agents=True)

            self.assertEqual(res.action, "reopened")
            self.assertEqual(len(res.panes), 3)

            splits = [c[1] for c in fake.calls if c[0] == "split_block"]
            self.assertEqual(splits[0][1], "right")
            self.assertEqual(splits[0][2], 70)
            self.assertEqual(splits[1][1], "below")
            self.assertEqual(splits[1][2], 60)

            sent_cmds = [c[1][1] for c in fake.calls if c[0] == "send_command"]
            self.assertEqual(sent_cmds, ["codex resume codex-fresh-1"])
            self.assertEqual(len(res.warnings), 1)
            self.assertIn("already running", res.warnings[0])

    def test_restore_closed_session_recreates_all_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")
            p1 = PaneSnapshot("block:b1", "window:w1", "session:sp", "side-projects", "homelab", "shell", cwd=tmp)
            p2 = PaneSnapshot("block:b2", "window:w2", "session:sp", "side-projects", "bible-app", "ui", cwd=tmp)
            store.record_snapshot(
                ServerSnapshot(
                    captured_at="2026-12-29T01:00:00Z",
                    sessions=[
                        SessionSnapshot(
                            session_id="session:sp",
                            label="side-projects",
                            tabs=[
                                TabSnapshot("window:w1", "session:sp", "side-projects", "homelab", panes=[p1], tiled_layout={"block_id": "block:b1"}),
                                TabSnapshot("window:w2", "session:sp", "side-projects", "bible-app", panes=[p2], tiled_layout={"block_id": "block:b2"}),
                            ],
                        )
                    ],
                )
            )
            # Now session closes
            store.record_snapshot(ServerSnapshot(captured_at="2026-12-29T01:05:00Z", sessions=[]))
            srow = store.get_session("side-projects")
            assert srow is not None
            self.assertEqual(srow["status"], "closed")

            fake = FakeRexClient(live_sessions=[])
            results = restore_session(srow, client=fake, store=store, resume_agents=False)
            self.assertEqual([r.window_label for r in results], ["homelab", "bible-app"])
            self.assertTrue(any(c[0] == "new_session" for c in fake.calls))
            self.assertTrue(any(c[0] == "close_window" for c in fake.calls))

    def test_restore_earlier_session_snapshot_skips_open_tabs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")
            p1 = PaneSnapshot("block:b1", "window:w1", "session:sp", "side-projects", "keep-me", "shell", cwd=tmp)
            p2 = PaneSnapshot("block:b2", "window:w2", "session:sp", "side-projects", "lost-tab", "ui", cwd=tmp)
            store.record_snapshot(
                ServerSnapshot(
                    captured_at="2026-12-29T01:00:00Z",
                    sessions=[
                        SessionSnapshot(
                            session_id="session:sp",
                            label="side-projects",
                            tabs=[
                                TabSnapshot("window:w1", "session:sp", "side-projects", "keep-me", panes=[p1], tiled_layout={"block_id": "block:b1"}),
                                TabSnapshot("window:w2", "session:sp", "side-projects", "lost-tab", panes=[p2], tiled_layout={"block_id": "block:b2"}),
                            ],
                        )
                    ],
                )
            )
            snaps = store.list_session_snapshots("session:sp")
            snap_row = store.get_session_snapshot(snaps[0]["id"])
            assert snap_row is not None

            fake = FakeRexClient(
                live_sessions=[
                    {
                        "session_id": "session:sp",
                        "label": "side-projects",
                        "windows": [{"window_id": "window:w1", "label": "keep-me", "layers": []}],
                    }
                ]
            )
            results = restore_session_snapshot(snap_row, client=fake, store=store, resume_agents=False)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].window_label, "lost-tab")


if __name__ == "__main__":
    unittest.main()
