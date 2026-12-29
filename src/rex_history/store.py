from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rex_history.models import PaneSnapshot, ServerSnapshot, SessionSnapshot, TabSnapshot

DEFAULT_DB_PATH = Path.home() / ".local/state/rex-history/history.db"
SCHEMA_VERSION = 2
DEFAULT_MAX_SNAPSHOTS_PER_SESSION = 50
DEFAULT_RETENTION_DAYS = 90
DEFAULT_LIST_LIMIT = 500

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS session_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    session_label TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    last_verified_at TEXT NOT NULL,
    layout_hash TEXT NOT NULL,
    tab_count INTEGER NOT NULL,
    pane_count INTEGER NOT NULL,
    summary TEXT NOT NULL,
    state_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_session_snapshots_session_id
    ON session_snapshots(session_id, id DESC);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    status TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    closed_at TEXT,
    tab_count INTEGER NOT NULL,
    pane_count INTEGER NOT NULL,
    summary TEXT NOT NULL,
    last_snapshot_id INTEGER REFERENCES session_snapshots(id)
);

CREATE INDEX IF NOT EXISTS idx_sessions_status_last_seen
    ON sessions(status, last_seen_at DESC);

CREATE TABLE IF NOT EXISTS tabs (
    window_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    session_label TEXT NOT NULL,
    label TEXT NOT NULL,
    status TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    closed_at TEXT,
    pane_count INTEGER NOT NULL,
    summary TEXT NOT NULL,
    layout_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tabs_status_last_seen
    ON tabs(status, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_tabs_session_id
    ON tabs(session_id);

CREATE TABLE IF NOT EXISTS panes (
    block_id TEXT PRIMARY KEY,
    window_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    session_label TEXT NOT NULL,
    window_label TEXT NOT NULL,
    label TEXT NOT NULL,
    status TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    closed_at TEXT,
    cwd TEXT,
    title TEXT,
    fg_process TEXT,
    agent_kind TEXT,
    agent_session_id TEXT,
    resume_cmd TEXT,
    agent_topic TEXT
);

CREATE INDEX IF NOT EXISTS idx_panes_status_last_seen
    ON panes(status, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_panes_window_id
    ON panes(window_id);
CREATE INDEX IF NOT EXISTS idx_panes_agent_session
    ON panes(agent_kind, agent_session_id);
"""


@dataclass
class RecordResult:
    sessions: int
    tabs: int
    panes: int
    new_snapshots: int
    newly_closed_sessions: int
    newly_closed_tabs: int
    newly_closed_panes: int
    pruned_snapshots: int = 0
    pruned_closed_items: int = 0


def default_db_path() -> Path:
    env = os.environ.get("REX_HISTORY_DB")
    return Path(env).expanduser() if env else DEFAULT_DB_PATH


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _session_hash(sess: SessionSnapshot) -> str:
    """Hash everything durable in one session except timestamps and volatile usage tickers."""
    sdict = sess.to_dict()
    if sess.label == "agent-usage":
        for tab in sdict.get("tabs") or []:
            tab["label"] = "<usage-ticker>"
            for pane in tab.get("panes") or []:
                pane["window_label"] = "<usage-ticker>"
                pane["title"] = None
    raw = json.dumps(sdict, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _tab_summary(tab: TabSnapshot) -> str:
    parts: List[str] = []
    for p in tab.panes:
        tag = f"[{p.agent.kind}]" if p.agent and p.agent.kind else ""
        parts.append(f"{p.label}{tag}")
    return ", ".join(parts)


def _session_summary(sess: SessionSnapshot) -> str:
    return ", ".join(t.label for t in sess.tabs)


class HistoryStore:
    def __init__(
        self,
        db_path: Optional[Path] = None,
        *,
        max_snapshots_per_session: Optional[int] = None,
        retention_days: Optional[int] = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_snapshots_per_session = (
            DEFAULT_MAX_SNAPSHOTS_PER_SESSION
            if max_snapshots_per_session is None
            else max(1, max_snapshots_per_session)
        )
        if max_snapshots_per_session is None:
            self.max_snapshots_per_session = max(
                1, _env_int("REX_HISTORY_MAX_SNAPSHOTS", DEFAULT_MAX_SNAPSHOTS_PER_SESSION)
            )
        self.retention_days = (
            _env_int("REX_HISTORY_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
            if retention_days is None
            else max(0, retention_days)
        )
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if ver == 0:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                # Drop legacy v1 tables if upgrading an existing unversioned v1 DB
                conn.execute("DROP TABLE IF EXISTS snapshots")
                conn.execute("DROP TABLE IF EXISTS topic_cache")
            conn.executescript(SCHEMA_SQL)
            if ver < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def get_known_topic(self, agent_kind: str, session_id: str) -> Tuple[bool, Optional[str]]:
        """Look up a previously extracted topic directly from panes (no separate cache table)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT agent_topic FROM panes
                WHERE agent_kind=? AND agent_session_id=? AND agent_topic IS NOT NULL
                ORDER BY last_seen_at DESC
                LIMIT 1
                """,
                (agent_kind, session_id),
            ).fetchone()
            if row is None:
                return False, None
            return True, row["agent_topic"]

    def record_snapshot(self, snapshot: ServerSnapshot) -> RecordResult:
        now = snapshot.captured_at
        live_session_ids = {s.session_id for s in snapshot.sessions}
        live_tabs: List[TabSnapshot] = []
        live_panes: List[PaneSnapshot] = []
        for sess in snapshot.sessions:
            for tab in sess.tabs:
                live_tabs.append(tab)
                live_panes.extend(tab.panes)
        live_window_ids = {t.window_id for t in live_tabs}
        live_block_ids = {p.block_id for p in live_panes}

        new_snapshots = 0
        pruned_snaps = 0
        pruned_closed = 0

        with self._connect() as conn:
            # 1. Per-session snapshots + sessions table upsert
            for sess in snapshot.sessions:
                shash = _session_hash(sess)
                ssummary = _session_summary(sess)
                stab_count = len(sess.tabs)
                spane_count = sum(len(t.panes) for t in sess.tabs)

                latest = conn.execute(
                    """
                    SELECT id, layout_hash FROM session_snapshots
                    WHERE session_id=?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (sess.session_id,),
                ).fetchone()

                if latest and latest["layout_hash"] == shash:
                    snap_id = int(latest["id"])
                    conn.execute(
                        "UPDATE session_snapshots SET last_verified_at=? WHERE id=?",
                        (now, snap_id),
                    )
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO session_snapshots
                            (session_id, session_label, captured_at, last_verified_at,
                             layout_hash, tab_count, pane_count, summary, state_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sess.session_id,
                            sess.label,
                            now,
                            now,
                            shash,
                            stab_count,
                            spane_count,
                            ssummary,
                            json.dumps(sess.to_dict(), separators=(",", ":")),
                        ),
                    )
                    snap_id = int(cur.lastrowid)
                    new_snapshots += 1

                conn.execute(
                    """
                    INSERT INTO sessions
                        (session_id, label, status, first_seen_at, last_seen_at,
                         closed_at, tab_count, pane_count, summary, last_snapshot_id)
                    VALUES (?, ?, 'live', ?, ?, NULL, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        label=excluded.label,
                        status='live',
                        last_seen_at=excluded.last_seen_at,
                        closed_at=NULL,
                        tab_count=excluded.tab_count,
                        pane_count=excluded.pane_count,
                        summary=excluded.summary,
                        last_snapshot_id=excluded.last_snapshot_id
                    """,
                    (
                        sess.session_id,
                        sess.label,
                        now,
                        now,
                        stab_count,
                        spane_count,
                        ssummary,
                        snap_id,
                    ),
                )

            # 2. Upsert live tabs
            for tab in live_tabs:
                conn.execute(
                    """
                    INSERT INTO tabs
                        (window_id, session_id, session_label, label, status,
                         first_seen_at, last_seen_at, closed_at, pane_count, summary, layout_json)
                    VALUES (?, ?, ?, ?, 'live', ?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(window_id) DO UPDATE SET
                        session_id=excluded.session_id,
                        session_label=excluded.session_label,
                        label=excluded.label,
                        status='live',
                        last_seen_at=excluded.last_seen_at,
                        closed_at=NULL,
                        pane_count=excluded.pane_count,
                        summary=excluded.summary,
                        layout_json=excluded.layout_json
                    """,
                    (
                        tab.window_id,
                        tab.session_id,
                        tab.session_label,
                        tab.label,
                        now,
                        now,
                        len(tab.panes),
                        _tab_summary(tab),
                        json.dumps(tab.to_dict(), separators=(",", ":")),
                    ),
                )

            # 3. Upsert live panes
            for pane in live_panes:
                agent = pane.agent
                conn.execute(
                    """
                    INSERT INTO panes
                        (block_id, window_id, session_id, session_label, window_label, label,
                         status, first_seen_at, last_seen_at, closed_at,
                         cwd, title, fg_process, agent_kind, agent_session_id, resume_cmd, agent_topic)
                    VALUES (?, ?, ?, ?, ?, ?, 'live', ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(block_id) DO UPDATE SET
                        window_id=excluded.window_id,
                        session_id=excluded.session_id,
                        session_label=excluded.session_label,
                        window_label=excluded.window_label,
                        label=excluded.label,
                        status='live',
                        last_seen_at=excluded.last_seen_at,
                        closed_at=NULL,
                        cwd=excluded.cwd,
                        title=excluded.title,
                        fg_process=excluded.fg_process,
                        agent_kind=excluded.agent_kind,
                        agent_session_id=excluded.agent_session_id,
                        resume_cmd=excluded.resume_cmd,
                        agent_topic=excluded.agent_topic
                    """,
                    (
                        pane.block_id,
                        pane.window_id,
                        pane.session_id,
                        pane.session_label,
                        pane.window_label,
                        pane.label,
                        now,
                        now,
                        pane.cwd,
                        pane.title,
                        pane.fg_process,
                        agent.kind if agent else None,
                        agent.session_id if agent else None,
                        agent.resume_cmd if agent else None,
                        agent.topic if agent else None,
                    ),
                )

            # 4. Mark disappeared sessions, tabs, and panes as closed
            prev_live_sessions = [
                r["session_id"]
                for r in conn.execute("SELECT session_id FROM sessions WHERE status='live'").fetchall()
            ]
            closed_sessions = [sid for sid in prev_live_sessions if sid not in live_session_ids]
            for sid in closed_sessions:
                conn.execute(
                    "UPDATE sessions SET status='closed', closed_at=? WHERE session_id=?",
                    (now, sid),
                )

            prev_live_tabs = [
                r["window_id"]
                for r in conn.execute("SELECT window_id FROM tabs WHERE status='live'").fetchall()
            ]
            closed_tabs = [wid for wid in prev_live_tabs if wid not in live_window_ids]
            for wid in closed_tabs:
                conn.execute(
                    "UPDATE tabs SET status='closed', closed_at=? WHERE window_id=?",
                    (now, wid),
                )

            prev_live_panes = [
                r["block_id"]
                for r in conn.execute("SELECT block_id FROM panes WHERE status='live'").fetchall()
            ]
            closed_panes = [bid for bid in prev_live_panes if bid not in live_block_ids]
            for bid in closed_panes:
                conn.execute(
                    "UPDATE panes SET status='closed', closed_at=? WHERE block_id=?",
                    (now, bid),
                )

            # 5. Bounded retention pruning (only runs when state changed)
            if new_snapshots or closed_sessions or closed_tabs or closed_panes:
                pruned_snaps, pruned_closed = self._prune_locked(conn, now)

        # Keep WAL & free pages bounded when mutations happened
        if new_snapshots or closed_sessions or closed_tabs or closed_panes or pruned_snaps or pruned_closed:
            self._maintenance()

        return RecordResult(
            sessions=len(snapshot.sessions),
            tabs=len(live_tabs),
            panes=len(live_panes),
            new_snapshots=new_snapshots,
            newly_closed_sessions=len(closed_sessions),
            newly_closed_tabs=len(closed_tabs),
            newly_closed_panes=len(closed_panes),
            pruned_snapshots=pruned_snaps,
            pruned_closed_items=pruned_closed,
        )

    def _prune_locked(self, conn: sqlite3.Connection, now_iso: str) -> Tuple[int, int]:
        pruned_snaps = 0
        pruned_closed = 0

        # Cap snapshots per session while ALWAYS preserving sessions.last_snapshot_id
        session_rows = conn.execute("SELECT session_id, last_snapshot_id FROM sessions").fetchall()
        for row in session_rows:
            sid = row["session_id"]
            pinned = row["last_snapshot_id"]
            cur = conn.execute(
                """
                DELETE FROM session_snapshots
                WHERE session_id=?
                  AND id != COALESCE(?, -1)
                  AND id NOT IN (
                      SELECT id FROM session_snapshots
                      WHERE session_id=?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (sid, pinned, sid, self.max_snapshots_per_session),
            )
            pruned_snaps += cur.rowcount

        # Prune old closed rows beyond retention_days (0 = keep forever)
        if self.retention_days > 0:
            try:
                now_dt = datetime.strptime(now_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            except ValueError:
                now_dt = datetime.now(timezone.utc)
            cutoff = (now_dt - timedelta(days=self.retention_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

            cur = conn.execute(
                "DELETE FROM panes WHERE status='closed' AND closed_at IS NOT NULL AND closed_at < ?",
                (cutoff,),
            )
            pruned_closed += cur.rowcount
            cur = conn.execute(
                "DELETE FROM tabs WHERE status='closed' AND closed_at IS NOT NULL AND closed_at < ?",
                (cutoff,),
            )
            pruned_closed += cur.rowcount
            # Remove expired closed sessions and their orphaned snapshots
            old_sids = [
                r["session_id"]
                for r in conn.execute(
                    "SELECT session_id FROM sessions WHERE status='closed' AND closed_at IS NOT NULL AND closed_at < ?",
                    (cutoff,),
                ).fetchall()
            ]
            for sid in old_sids:
                conn.execute("DELETE FROM sessions WHERE session_id=?", (sid,))
                cur_s = conn.execute("DELETE FROM session_snapshots WHERE session_id=?", (sid,))
                pruned_snaps += cur_s.rowcount
                pruned_closed += 1

        return pruned_snaps, pruned_closed

    def _maintenance(self) -> None:
        try:
            with self._connect() as conn:
                conn.execute("PRAGMA incremental_vacuum(64)")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass

    # --- Lightweight listing queries (NEVER select layout_json / state_json) ---

    def list_sessions(
        self, *, status: Optional[str] = None, limit: int = DEFAULT_LIST_LIMIT
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if status in ("live", "closed"):
            clauses.append("s.status=?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT s.session_id, s.label, s.status, s.first_seen_at, s.last_seen_at,
                   s.closed_at, s.tab_count, s.pane_count, s.summary, s.last_snapshot_id,
                   (SELECT COUNT(*) FROM session_snapshots ss WHERE ss.session_id = s.session_id) AS snapshot_count
            FROM sessions s
            {where}
            ORDER BY CASE s.status WHEN 'live' THEN 0 ELSE 1 END, s.last_seen_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_session_snapshots(
        self, session_id: str, *, limit: int = DEFAULT_MAX_SNAPSHOTS_PER_SESSION
    ) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, session_id, session_label, captured_at, last_verified_at,
                       layout_hash, tab_count, pane_count, summary
                FROM session_snapshots
                WHERE session_id=?
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_tabs(
        self,
        *,
        status: Optional[str] = None,
        session: Optional[str] = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if status in ("live", "closed"):
            clauses.append("status=?")
            params.append(status)
        if session:
            clauses.append("(session_label=? OR session_id=?)")
            params.extend([session, session])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT window_id, session_id, session_label, label, status,
                   first_seen_at, last_seen_at, closed_at, pane_count, summary
            FROM tabs
            {where}
            ORDER BY CASE status WHEN 'live' THEN 0 ELSE 1 END, last_seen_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_panes(
        self,
        *,
        status: Optional[str] = None,
        session: Optional[str] = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if status in ("live", "closed"):
            clauses.append("status=?")
            params.append(status)
        if session:
            clauses.append("(session_label=? OR session_id=?)")
            params.extend([session, session])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT block_id, window_id, session_id, session_label, window_label, label,
                   status, first_seen_at, last_seen_at, closed_at, cwd, title,
                   fg_process, agent_kind, agent_session_id, resume_cmd, agent_topic
            FROM panes
            {where}
            ORDER BY CASE status WHEN 'live' THEN 0 ELSE 1 END, last_seen_at DESC
            LIMIT ?
        """
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    # --- Single-item getters (load JSON blob only when needed) ---

    def get_session(self, ref: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id=? OR label=? ORDER BY last_seen_at DESC LIMIT 1",
                (ref, ref),
            ).fetchone()
            if row:
                return dict(row)
            rows = conn.execute(
                "SELECT * FROM sessions WHERE session_id LIKE ? ORDER BY last_seen_at DESC",
                (f"%{ref}",),
            ).fetchall()
            return dict(rows[0]) if len(rows) == 1 else None

    def get_session_snapshot(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM session_snapshots WHERE id=?", (snapshot_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_tab(self, ref: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tabs WHERE window_id=?", (ref,)).fetchone()
            if row:
                return dict(row)
            rows = conn.execute(
                "SELECT * FROM tabs WHERE window_id LIKE ? ORDER BY last_seen_at DESC",
                (f"%{ref}",),
            ).fetchall()
            return dict(rows[0]) if len(rows) == 1 else None

    def get_pane(self, ref: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM panes WHERE block_id=?", (ref,)).fetchone()
            if row:
                return dict(row)
            rows = conn.execute(
                "SELECT * FROM panes WHERE block_id LIKE ? ORDER BY last_seen_at DESC",
                (f"%{ref}",),
            ).fetchall()
            return dict(rows[0]) if len(rows) == 1 else None

    def get_live_agent_sessions(self) -> Dict[str, Dict[str, str]]:
        """Map live agent_session_id -> metadata for duplicate-resume protection."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT agent_session_id, agent_kind, session_label, window_label, label, block_id
                FROM panes
                WHERE status='live' AND agent_session_id IS NOT NULL AND agent_session_id != ''
                """
            ).fetchall()
            return {
                r["agent_session_id"]: {
                    "agent_kind": r["agent_kind"] or "",
                    "session_label": r["session_label"],
                    "window_label": r["window_label"],
                    "label": r["label"],
                    "block_id": r["block_id"],
                }
                for r in rows
            }

    def get_stats(self) -> Dict[str, Any]:
        with self._connect() as conn:
            snap_count = conn.execute("SELECT COUNT(*) FROM session_snapshots").fetchone()[0]
            latest = conn.execute(
                "SELECT id, captured_at, last_verified_at FROM session_snapshots ORDER BY last_verified_at DESC LIMIT 1"
            ).fetchone()
            live_sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE status='live'").fetchone()[0]
            closed_sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE status='closed'").fetchone()[0]
            live_tabs = conn.execute("SELECT COUNT(*) FROM tabs WHERE status='live'").fetchone()[0]
            closed_tabs = conn.execute("SELECT COUNT(*) FROM tabs WHERE status='closed'").fetchone()[0]
            live_panes = conn.execute("SELECT COUNT(*) FROM panes WHERE status='live'").fetchone()[0]
            closed_panes = conn.execute("SELECT COUNT(*) FROM panes WHERE status='closed'").fetchone()[0]
            db_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
            wal_path = Path(str(self.db_path) + "-wal")
            wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
            return {
                "db_path": str(self.db_path),
                "db_bytes": db_bytes,
                "wal_bytes": wal_bytes,
                "max_snapshots_per_session": self.max_snapshots_per_session,
                "retention_days": self.retention_days,
                "snapshots": snap_count,
                "latest_captured_at": latest["captured_at"] if latest else None,
                "latest_verified_at": latest["last_verified_at"] if latest else None,
                "live_sessions": live_sessions,
                "closed_sessions": closed_sessions,
                "live_tabs": live_tabs,
                "closed_tabs": closed_tabs,
                "live_panes": live_panes,
                "closed_panes": closed_panes,
            }
