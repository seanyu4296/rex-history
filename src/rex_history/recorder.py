from __future__ import annotations

import fcntl
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from rex_history.agent_detect import detect_agent, extract_topic
from rex_history.models import (
    PaneSnapshot,
    ServerSnapshot,
    SessionSnapshot,
    TabSnapshot,
)
from rex_history.rex_client import RexClient, RexError
from rex_history.store import HistoryStore, RecordResult

MAX_PROBE_WORKERS = 4


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _try_save_lock(db_path: Path) -> Iterator[bool]:
    """Non-blocking exclusive lock so overlapping launchd runs never pile up."""
    lock_path = db_path.parent / "save.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+")
    acquired = False
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def _extract_cwd(process_info: Optional[Dict[str, Any]], pwd_info: Optional[Dict[str, Any]]) -> Optional[str]:
    fg = (process_info or {}).get("foreground") or {}
    if fg.get("cwd"):
        return str(fg["cwd"])
    for anc in (process_info or {}).get("ancestors") or []:
        if anc.get("cwd"):
            return str(anc["cwd"])
    if pwd_info:
        for key in ("cwd", "pwd", "path", "dir"):
            if pwd_info.get(key):
                return str(pwd_info[key])
    return None


def _extract_fg_name(process_info: Optional[Dict[str, Any]]) -> Optional[str]:
    fg = (process_info or {}).get("foreground") or {}
    return fg.get("argv0") or fg.get("name")


def _inspect_block(
    client: RexClient,
    session_id: str,
    session_label: str,
    window_id: str,
    window_label: str,
    block_meta: Dict[str, Any],
    layer_kind: str,
) -> PaneSnapshot:
    block_id = block_meta["block_id"]
    label = block_meta.get("label") or "shell"

    process_info: Optional[Dict[str, Any]] = None
    title_info: Optional[Dict[str, Any]] = None
    resume_info: Optional[Dict[str, Any]] = None
    pwd_info: Optional[Dict[str, Any]] = None

    if block_meta.get("creator_name") == "com.superlogical.terminal":
        try:
            process_info = client.block_call(session_id, block_id, "process")
        except RexError:
            pass
        try:
            title_info = client.block_call(session_id, block_id, "title")
        except RexError:
            pass
        try:
            resume_info = client.block_call(session_id, block_id, "program_resume_records")
        except RexError:
            pass
        if not _extract_cwd(process_info, None):
            try:
                pwd_info = client.block_call(session_id, block_id, "pwd")
            except RexError:
                pass

    cwd = _extract_cwd(process_info, pwd_info)
    title = (title_info or {}).get("title") or None
    fg_process = _extract_fg_name(process_info)
    agent = detect_agent(process_info, resume_info, probe_system=True)

    return PaneSnapshot(
        block_id=block_id,
        window_id=window_id,
        session_id=session_id,
        session_label=session_label,
        window_label=window_label,
        label=label,
        cwd=cwd,
        title=title,
        fg_process=fg_process,
        agent=agent,
        layer_kind=layer_kind,
    )


def capture_live_snapshot(
    client: RexClient,
    store: Optional[HistoryStore] = None,
    *,
    max_workers: int = MAX_PROBE_WORKERS,
) -> ServerSnapshot:
    now = utc_now_iso()
    sessions_meta = client.list_sessions()

    inspected: List[Dict[str, Any]] = []
    for meta in sessions_meta:
        inspected.append(client.inspect_session(meta["session_id"]))

    block_tasks: List[Tuple[str, str, str, str, Dict[str, Any], str]] = []
    for sess in inspected:
        sid = sess["session_id"]
        slabel = sess.get("label") or sid
        for win in sess.get("windows") or []:
            wid = win["window_id"]
            wlabel = win.get("label") or wid
            for layer in win.get("layers") or []:
                lkind = layer.get("kind") or "tiled"
                for blk in layer.get("blocks") or []:
                    block_tasks.append((sid, slabel, wid, wlabel, blk, lkind))

    panes_by_id: Dict[str, PaneSnapshot] = {}
    if block_tasks:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(block_tasks))) as pool:
            futures = {
                pool.submit(_inspect_block, client, *task): task[4]["block_id"]
                for task in block_tasks
            }
            for fut in as_completed(futures):
                pane = fut.result()
                panes_by_id[pane.block_id] = pane

    # Populate agent topics, reusing any topic already recorded in panes (avoids disk reads)
    seen_topics: Dict[Tuple[str, str], Optional[str]] = {}
    for pane in panes_by_id.values():
        if not (pane.agent and pane.agent.kind and pane.agent.session_id):
            continue
        key = (pane.agent.kind, pane.agent.session_id)
        if key not in seen_topics:
            topic: Optional[str] = None
            hit = False
            if store is not None:
                hit, topic = store.get_known_topic(key[0], key[1])
            if not hit:
                topic = extract_topic(key[0], key[1], pane.cwd)
            seen_topics[key] = topic
        pane.agent.topic = seen_topics[key]

    session_snaps: List[SessionSnapshot] = []
    for sess in inspected:
        sid = sess["session_id"]
        slabel = sess.get("label") or sid
        tab_snaps: List[TabSnapshot] = []
        for win in sess.get("windows") or []:
            wid = win["window_id"]
            wlabel = win.get("label") or wid
            tiled_layout: Optional[Dict[str, Any]] = None
            tab_panes: List[PaneSnapshot] = []
            for layer in win.get("layers") or []:
                if layer.get("kind") == "tiled" and tiled_layout is None:
                    tiled_layout = layer.get("layout")
                for blk in layer.get("blocks") or []:
                    bid = blk["block_id"]
                    if bid in panes_by_id:
                        tab_panes.append(panes_by_id[bid])
            tab_snaps.append(
                TabSnapshot(
                    window_id=wid,
                    session_id=sid,
                    session_label=slabel,
                    label=wlabel,
                    focused_block_id=win.get("focused_block_id"),
                    tiled_layout=tiled_layout,
                    panes=tab_panes,
                )
            )
        session_snaps.append(
            SessionSnapshot(
                session_id=sid,
                label=slabel,
                active_window_id=sess.get("active_window_id"),
                tabs=tab_snaps,
            )
        )

    return ServerSnapshot(captured_at=now, sessions=session_snaps)


def record_now(
    client: Optional[RexClient] = None,
    store: Optional[HistoryStore] = None,
) -> Optional[RecordResult]:
    """Capture live Rex state and save to SQLite. Returns None if another save holds the lock."""
    db = store or HistoryStore()
    with _try_save_lock(db.db_path) as acquired:
        if not acquired:
            return None
        rex = client or RexClient()
        snapshot = capture_live_snapshot(rex, db)
        return db.record_snapshot(snapshot)
