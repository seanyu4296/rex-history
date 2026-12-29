from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from rex_history.models import AgentInfo, PaneSnapshot, ServerSnapshot, SessionSnapshot, TabSnapshot
from rex_history.store import HistoryStore


def _make_snapshot(
    captured_at: str,
    *,
    include_reader: bool = True,
    include_personal: bool = True,
    work_tab_label: str = "api",
) -> ServerSnapshot:
    sessions = []
    if include_personal:
        p1 = PaneSnapshot(
            block_id="block:01a20000-0000-7000-8000-000000000001",
            window_id="window:01a20000-0000-7000-8000-000000000010",
            session_id="session:01a20000-0000-7000-8000-000000000100",
            session_label="personal",
            window_label="infra",
            label="backups",
            cwd="/Users/alice/code/infra",
            agent=AgentInfo(
                kind="claude",
                session_id="aaaaaaaa-1111-4111-8111-111111111111",
                resume_cmd="claude --resume aaaaaaaa-1111-4111-8111-111111111111",
                topic="Offsite backup",
            ),
        )
        tabs = [
            TabSnapshot(
                window_id=p1.window_id,
                session_id=p1.session_id,
                session_label="personal",
                label="infra",
                focused_block_id=p1.block_id,
                tiled_layout={"block_id": p1.block_id},
                panes=[p1],
            )
        ]
        if include_reader:
            p2 = PaneSnapshot(
                block_id="block:01a20000-0000-7000-8000-000000000002",
                window_id="window:01a20000-0000-7000-8000-000000000020",
                session_id=p1.session_id,
                session_label="personal",
                window_label="reader-app",
                label="ui",
                cwd="/Users/alice/code/reader-app",
                agent=AgentInfo(
                    kind="agy",
                    session_id="bbbbbbbb-2222-4222-8222-222222222222",
                    resume_cmd="agy --conversation=bbbbbbbb-2222-4222-8222-222222222222",
                    topic="simplify ui",
                ),
            )
            tabs.append(
                TabSnapshot(
                    window_id=p2.window_id,
                    session_id=p2.session_id,
                    session_label="personal",
                    label="reader-app",
                    focused_block_id=p2.block_id,
                    tiled_layout={"block_id": p2.block_id},
                    panes=[p2],
                )
            )
        sessions.append(
            SessionSnapshot(
                session_id=p1.session_id,
                label="personal",
                active_window_id=p1.window_id,
                tabs=tabs,
            )
        )

    px = PaneSnapshot(
        block_id="block:01a20000-0000-7000-8000-000000000099",
        window_id="window:01a20000-0000-7000-8000-000000000090",
        session_id="session:01a20000-0000-7000-8000-000000000900",
        session_label="work",
        window_label=work_tab_label,
        label="shell",
        cwd="/Users/alice/work",
    )
    sessions.append(
        SessionSnapshot(
            session_id=px.session_id,
            label="work",
            active_window_id=px.window_id,
            tabs=[
                TabSnapshot(
                    window_id=px.window_id,
                    session_id=px.session_id,
                    session_label="work",
                    label=work_tab_label,
                    tiled_layout={"block_id": px.block_id},
                    panes=[px],
                )
            ],
        )
    )
    return ServerSnapshot(captured_at=captured_at, sessions=sessions)


class TestHistoryStoreV2(unittest.TestCase):
    def test_per_session_snapshots_and_close_revive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")

            r1 = store.record_snapshot(_make_snapshot("2026-12-29T01:00:00Z"))
            self.assertEqual(r1.new_snapshots, 2)

            r2 = store.record_snapshot(_make_snapshot("2026-12-29T01:05:00Z"))
            self.assertEqual(r2.new_snapshots, 0)

            # Changing work only creates a snapshot for work, NOT personal
            r3 = store.record_snapshot(_make_snapshot("2026-12-29T01:10:00Z", work_tab_label="billing"))
            self.assertEqual(r3.new_snapshots, 1)
            sp = store.get_session("personal")
            assert sp is not None
            self.assertEqual(len(store.list_session_snapshots(sp["session_id"])), 1)

            # Closing personal session preserves its last_snapshot_id
            r4 = store.record_snapshot(
                _make_snapshot("2026-12-29T01:15:00Z", include_personal=False, work_tab_label="billing")
            )
            self.assertEqual(r4.newly_closed_sessions, 1)
            self.assertEqual(r4.newly_closed_tabs, 2)
            closed_sess = store.list_sessions(status="closed")
            self.assertEqual(len(closed_sess), 1)
            self.assertEqual(closed_sess[0]["label"], "personal")
            self.assertIsNotNone(closed_sess[0]["last_snapshot_id"])

            # Listing queries must NOT load heavy JSON blobs
            self.assertNotIn("state_json", closed_sess[0])
            tabs = store.list_tabs()
            self.assertNotIn("layout_json", tabs[0])

            # Known topic cache works via panes table without extra table
            hit, topic = store.get_known_topic("agy", "bbbbbbbb-2222-4222-8222-222222222222")
            self.assertTrue(hit)
            self.assertEqual(topic, "simplify ui")

    def test_snapshot_cap_and_retention_pruning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(
                Path(tmp) / "history.db",
                max_snapshots_per_session=2,
                retention_days=30,
            )
            for idx in range(4):
                store.record_snapshot(
                    _make_snapshot(f"2026-12-29T01:0{idx}:00Z", work_tab_label=f"tab-{idx}")
                )
            work = store.get_session("work")
            assert work is not None
            snaps = store.list_session_snapshots(work["session_id"])
            self.assertEqual(len(snaps), 2)

            store.record_snapshot(
                _make_snapshot("2026-12-29T02:00:00Z", include_personal=False, work_tab_label="tab-3")
            )
            self.assertEqual(len(store.list_sessions(status="closed")), 1)

            r_future = store.record_snapshot(
                _make_snapshot("2027-02-15T02:00:00Z", include_personal=False, work_tab_label="tab-4")
            )
            self.assertGreater(r_future.pruned_closed_items, 0)
            self.assertEqual(len(store.list_sessions(status="closed")), 0)

    def test_agent_usage_ticker_churn_is_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HistoryStore(Path(tmp) / "history.db")

            def _usage_snap(ts: str, pct: str) -> ServerSnapshot:
                p = PaneSnapshot("block:u1", "window:u1", "session:u", "agent-usage", pct, "agent-usage:tab")
                t = TabSnapshot("window:u1", "session:u", "agent-usage", pct, panes=[p], tiled_layout={"block_id": "block:u1"})
                return ServerSnapshot(ts, [SessionSnapshot("session:u", "agent-usage", tabs=[t])])

            r1 = store.record_snapshot(_usage_snap("2026-12-29T01:00:00Z", "✳ 5h 36%"))
            r2 = store.record_snapshot(_usage_snap("2026-12-29T01:05:00Z", "✳ 5h 100%"))
            self.assertEqual(r1.new_snapshots, 1)
            self.assertEqual(r2.new_snapshots, 0)


if __name__ == "__main__":
    unittest.main()
