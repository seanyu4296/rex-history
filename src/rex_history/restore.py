from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rex_history.models import AgentInfo, PaneSnapshot, SessionSnapshot, TabSnapshot
from rex_history.rex_client import RexClient, RexError
from rex_history.store import HistoryStore


@dataclass
class RestoredPane:
    old_block_id: str
    new_block_id: str
    label: str
    cwd: str
    resumed_cmd: Optional[str] = None
    warning: Optional[str] = None


@dataclass
class RestoreResult:
    action: str  # "focused", "reopened", "dry_run"
    session_id: str
    session_label: str
    window_id: str
    window_label: str
    panes: List[RestoredPane] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _safe_cwd(cwd: Optional[str]) -> str:
    if cwd and os.path.isdir(cwd):
        return cwd
    return str(Path.home())


def _extract_block_id(resp: Dict[str, Any]) -> str:
    bids = resp.get("block_ids")
    if isinstance(bids, list) and bids:
        return str(bids[0])
    for key in ("block_id", "focused_block_id"):
        if resp.get(key):
            return str(resp[key])
    win = resp.get("window") or {}
    if win.get("focused_block_id"):
        return str(win["focused_block_id"])
    raise RexError(f"Could not find created block_id in rex response: {resp}")


def _extract_window_id(resp: Dict[str, Any]) -> str:
    if resp.get("window_id"):
        return str(resp["window_id"])
    win = resp.get("window") or {}
    if win.get("window_id"):
        return str(win["window_id"])
    raise RexError(f"Could not find created window_id in rex response: {resp}")


def _leftmost_block_id(node: Optional[Dict[str, Any]]) -> Optional[str]:
    if not node:
        return None
    if node.get("block_id"):
        return str(node["block_id"])
    split = node.get("split")
    if split:
        return _leftmost_block_id(split.get("before"))
    return None


def _resolve_target_session(
    client: RexClient,
    preferred_session_id: Optional[str],
    preferred_session_label: str,
    *,
    target_session_override: Optional[str] = None,
    initial_cwd: Optional[str] = None,
    dry_run: bool = False,
) -> Tuple[str, str, Optional[str]]:
    """Return (session_id, session_label, initial_window_to_cleanup_or_None)."""
    live_sessions = client.list_sessions()

    if target_session_override:
        for s in live_sessions:
            if s.get("session_id") == target_session_override or s.get("label") == target_session_override:
                return s["session_id"], s.get("label") or s["session_id"], None
        if dry_run:
            return f"new-session:{target_session_override}", target_session_override, None
        created = client.new_session(target_session_override, cwd=_safe_cwd(initial_cwd))
        return created.get("session_id") or "", target_session_override, created.get("window_id")

    if preferred_session_id:
        for s in live_sessions:
            if s.get("session_id") == preferred_session_id:
                return s["session_id"], s.get("label") or preferred_session_label, None

    if preferred_session_label:
        for s in live_sessions:
            if s.get("label") == preferred_session_label:
                return s["session_id"], s.get("label") or preferred_session_label, None

    label = preferred_session_label or "restored"
    if dry_run:
        return f"new-session:{label}", label, None
    created = client.new_session(label, cwd=_safe_cwd(initial_cwd))
    return created.get("session_id") or "", label, created.get("window_id")


def _find_live_session(client: RexClient, session_id: str, label: str) -> Optional[Dict[str, Any]]:
    live_sessions = client.list_sessions()
    for s in live_sessions:
        if s.get("session_id") == session_id:
            return s
    for s in live_sessions:
        if s.get("label") == label:
            return s
    return None


def _is_window_live(client: RexClient, session_id: str, window_id: str) -> bool:
    try:
        sess = client.inspect_session(session_id)
    except RexError:
        return False
    return any(w.get("window_id") == window_id for w in (sess.get("windows") or []))


def _is_block_live(client: RexClient, session_id: str, block_id: str) -> bool:
    try:
        sess = client.inspect_session(session_id)
    except RexError:
        return False
    for w in sess.get("windows") or []:
        for layer in w.get("layers") or []:
            for blk in layer.get("blocks") or []:
                if blk.get("block_id") == block_id:
                    return True
    return False


def _maybe_resume_pane(
    client: RexClient,
    session_id: str,
    new_block_id: str,
    pane: PaneSnapshot,
    *,
    resume_agents: bool,
    force_resume: bool,
    live_agents: Dict[str, Dict[str, str]],
    dry_run: bool,
) -> Tuple[Optional[str], Optional[str]]:
    if not resume_agents or not pane.agent or not pane.agent.resume_cmd:
        return None, None
    sid = pane.agent.session_id
    if sid and not force_resume and sid in live_agents:
        holder = live_agents[sid]
        warn = (
            f"Skipped resume for '{pane.label}' ({pane.agent.kind} {sid[:8]}): "
            f"already running in {holder['session_label']} / {holder['window_label']}"
        )
        return None, warn
    if not dry_run:
        client.send_command(session_id, new_block_id, pane.agent.resume_cmd)
    if sid:
        # Prevent duplicate resume within the same multi-tab restore batch
        live_agents[sid] = {
            "agent_kind": pane.agent.kind,
            "session_label": pane.session_label,
            "window_label": pane.window_label,
            "label": pane.label,
            "block_id": new_block_id,
        }
    return pane.agent.resume_cmd, None


def restore_tab(
    tab_row: Dict[str, Any],
    *,
    client: Optional[RexClient] = None,
    store: Optional[HistoryStore] = None,
    resume_agents: bool = True,
    force_resume: bool = False,
    target_session: Optional[str] = None,
    focus: bool = True,
    dry_run: bool = False,
    _live_agents: Optional[Dict[str, Dict[str, str]]] = None,
) -> RestoreResult:
    rex = client or RexClient()
    db = store or HistoryStore()

    tab = TabSnapshot.from_dict(json.loads(tab_row["layout_json"]))

    if not target_session and _is_window_live(rex, tab.session_id, tab.window_id):
        if not dry_run:
            rex.focus_window(tab.session_id, tab.window_id)
            rex.select_session_in_app(tab.session_id)
        return RestoreResult(
            action="dry_run" if dry_run else "focused",
            session_id=tab.session_id,
            session_label=tab.session_label,
            window_id=tab.window_id,
            window_label=tab.label,
        )

    panes_by_id: Dict[str, PaneSnapshot] = {p.block_id: p for p in tab.panes}
    first_old_id = _leftmost_block_id(tab.tiled_layout) or (
        tab.panes[0].block_id if tab.panes else None
    )
    first_pane = panes_by_id.get(first_old_id) if first_old_id else None
    first_cwd = _safe_cwd(first_pane.cwd if first_pane else None)

    session_id, session_label, temp_win = _resolve_target_session(
        rex,
        tab.session_id,
        tab.session_label,
        target_session_override=target_session,
        initial_cwd=first_cwd,
        dry_run=dry_run,
    )

    live_agents = _live_agents if _live_agents is not None else db.get_live_agent_sessions()
    created_map: Dict[str, str] = {}
    restored_panes: List[RestoredPane] = []
    warnings: List[str] = []

    if dry_run:
        new_window_id = f"dry-window:{tab.label}"
        for idx, pane in enumerate(tab.panes):
            fake_bid = f"dry-block:{idx}"
            cmd, warn = _maybe_resume_pane(
                rex,
                session_id,
                fake_bid,
                pane,
                resume_agents=resume_agents,
                force_resume=force_resume,
                live_agents=live_agents,
                dry_run=True,
            )
            if warn:
                warnings.append(warn)
            restored_panes.append(
                RestoredPane(
                    old_block_id=pane.block_id,
                    new_block_id=fake_bid,
                    label=pane.label,
                    cwd=_safe_cwd(pane.cwd),
                    resumed_cmd=cmd,
                    warning=warn,
                )
            )
        return RestoreResult(
            action="dry_run",
            session_id=session_id,
            session_label=session_label,
            window_id=new_window_id,
            window_label=tab.label,
            panes=restored_panes,
            warnings=warnings,
        )

    win_resp = rex.new_window(session_id, tab.label, cwd=first_cwd, focus=focus)
    new_window_id = _extract_window_id(win_resp)
    root_anchor = _extract_block_id(win_resp)

    if temp_win and temp_win != new_window_id:
        try:
            rex.close_window(session_id, temp_win)
        except RexError:
            pass

    def _build(node: Dict[str, Any], anchor_block_id: str) -> None:
        if node.get("block_id"):
            old_bid = str(node["block_id"])
            pane = panes_by_id.get(old_bid)
            if pane and pane.label:
                rex.set_block_label(session_id, anchor_block_id, pane.label)
            created_map[old_bid] = anchor_block_id
            return

        split = node.get("split")
        if not split:
            return
        direction = "right" if split.get("direction") == "horizontal" else "below"
        ratio = float(split.get("ratio", 0.5))
        after_pct = max(10, min(90, round((1.0 - ratio) * 100)))

        after_node = split.get("after") or {}
        after_first_id = _leftmost_block_id(after_node)
        after_pane = panes_by_id.get(after_first_id) if after_first_id else None
        after_cwd = _safe_cwd(after_pane.cwd if after_pane else first_cwd)
        after_label = after_pane.label if after_pane else None

        split_resp = rex.split_block(
            session_id,
            anchor_block_id,
            direction=direction,
            ratio_pct=after_pct,
            cwd=after_cwd,
            label=after_label,
            focus=False,
        )
        after_anchor = _extract_block_id(split_resp)

        _build(split.get("before") or {}, anchor_block_id)
        _build(after_node, after_anchor)

    if tab.tiled_layout:
        _build(tab.tiled_layout, root_anchor)
    else:
        prev_anchor = root_anchor
        for idx, pane in enumerate(tab.panes):
            if idx == 0:
                if pane.label:
                    rex.set_block_label(session_id, prev_anchor, pane.label)
                created_map[pane.block_id] = prev_anchor
            else:
                split_resp = rex.split_block(
                    session_id,
                    prev_anchor,
                    direction="right",
                    ratio_pct=50,
                    cwd=_safe_cwd(pane.cwd),
                    label=pane.label,
                    focus=False,
                )
                prev_anchor = _extract_block_id(split_resp)
                created_map[pane.block_id] = prev_anchor

    for pane in tab.panes:
        new_bid = created_map.get(pane.block_id)
        if not new_bid:
            continue
        cmd, warn = _maybe_resume_pane(
            rex,
            session_id,
            new_bid,
            pane,
            resume_agents=resume_agents,
            force_resume=force_resume,
            live_agents=live_agents,
            dry_run=False,
        )
        if warn:
            warnings.append(warn)
        restored_panes.append(
            RestoredPane(
                old_block_id=pane.block_id,
                new_block_id=new_bid,
                label=pane.label,
                cwd=_safe_cwd(pane.cwd),
                resumed_cmd=cmd,
                warning=warn,
            )
        )

    if focus:
        if tab.focused_block_id and tab.focused_block_id in created_map:
            try:
                rex.focus_block(session_id, created_map[tab.focused_block_id])
            except RexError:
                pass
        rex.select_session_in_app(session_id)

    return RestoreResult(
        action="reopened",
        session_id=session_id,
        session_label=session_label,
        window_id=new_window_id,
        window_label=tab.label,
        panes=restored_panes,
        warnings=warnings,
    )


def restore_pane(
    pane_row: Dict[str, Any],
    *,
    client: Optional[RexClient] = None,
    store: Optional[HistoryStore] = None,
    resume_agents: bool = True,
    force_resume: bool = False,
    target_session: Optional[str] = None,
    as_split: bool = False,
    focus: bool = True,
    dry_run: bool = False,
) -> RestoreResult:
    rex = client or RexClient()
    db = store or HistoryStore()

    pane = PaneSnapshot(
        block_id=pane_row["block_id"],
        window_id=pane_row["window_id"],
        session_id=pane_row["session_id"],
        session_label=pane_row["session_label"],
        window_label=pane_row["window_label"],
        label=pane_row["label"],
        cwd=pane_row.get("cwd"),
        title=pane_row.get("title"),
        fg_process=pane_row.get("fg_process"),
        agent=(
            AgentInfo(
                kind=pane_row.get("agent_kind") or "",
                session_id=pane_row.get("agent_session_id"),
                resume_cmd=pane_row.get("resume_cmd"),
                topic=pane_row.get("agent_topic"),
            )
            if (pane_row.get("agent_kind") or pane_row.get("resume_cmd"))
            else None
        ),
    )

    if not target_session and not as_split and _is_block_live(rex, pane.session_id, pane.block_id):
        if not dry_run:
            rex.focus_block(pane.session_id, pane.block_id)
            rex.select_session_in_app(pane.session_id)
        return RestoreResult(
            action="dry_run" if dry_run else "focused",
            session_id=pane.session_id,
            session_label=pane.session_label,
            window_id=pane.window_id,
            window_label=pane.window_label,
        )

    cwd = _safe_cwd(pane.cwd)
    live_agents = db.get_live_agent_sessions()
    warnings: List[str] = []

    if as_split and os.environ.get("REX_BLOCK"):
        anchor = os.environ["REX_BLOCK"]
        if dry_run:
            cmd, warn = _maybe_resume_pane(
                rex, anchor, "dry-split", pane,
                resume_agents=resume_agents, force_resume=force_resume,
                live_agents=live_agents, dry_run=True,
            )
            if warn:
                warnings.append(warn)
            return RestoreResult(
                action="dry_run",
                session_id=anchor,
                session_label="(current)",
                window_id="(current)",
                window_label=pane.window_label,
                panes=[RestoredPane(pane.block_id, "dry-split", pane.label, cwd, cmd, warn)],
                warnings=warnings,
            )
        resp = rex.split_block(
            anchor, anchor, direction="right", ratio_pct=50,
            cwd=cwd, label=pane.label, focus=focus,
        )
        new_bid = _extract_block_id(resp)
        cmd, warn = _maybe_resume_pane(
            rex, anchor, new_bid, pane,
            resume_agents=resume_agents, force_resume=force_resume,
            live_agents=live_agents, dry_run=False,
        )
        if warn:
            warnings.append(warn)
        return RestoreResult(
            action="reopened",
            session_id=anchor,
            session_label="(current)",
            window_id="(current)",
            window_label=pane.window_label,
            panes=[RestoredPane(pane.block_id, new_bid, pane.label, cwd, cmd, warn)],
            warnings=warnings,
        )

    session_id, session_label, temp_win = _resolve_target_session(
        rex,
        pane.session_id,
        pane.session_label,
        target_session_override=target_session,
        initial_cwd=cwd,
        dry_run=dry_run,
    )
    tab_label = pane.window_label or pane.label

    if dry_run:
        cmd, warn = _maybe_resume_pane(
            rex, session_id, "dry-block:0", pane,
            resume_agents=resume_agents, force_resume=force_resume,
            live_agents=live_agents, dry_run=True,
        )
        if warn:
            warnings.append(warn)
        return RestoreResult(
            action="dry_run",
            session_id=session_id,
            session_label=session_label,
            window_id=f"dry-window:{tab_label}",
            window_label=tab_label,
            panes=[RestoredPane(pane.block_id, "dry-block:0", pane.label, cwd, cmd, warn)],
            warnings=warnings,
        )

    win_resp = rex.new_window(session_id, tab_label, cwd=cwd, focus=focus)
    new_wid = _extract_window_id(win_resp)
    new_bid = _extract_block_id(win_resp)
    if pane.label:
        rex.set_block_label(session_id, new_bid, pane.label)
    if temp_win and temp_win != new_wid:
        try:
            rex.close_window(session_id, temp_win)
        except RexError:
            pass

    cmd, warn = _maybe_resume_pane(
        rex, session_id, new_bid, pane,
        resume_agents=resume_agents, force_resume=force_resume,
        live_agents=live_agents, dry_run=False,
    )
    if warn:
        warnings.append(warn)
    if focus:
        rex.select_session_in_app(session_id)

    return RestoreResult(
        action="reopened",
        session_id=session_id,
        session_label=session_label,
        window_id=new_wid,
        window_label=tab_label,
        panes=[RestoredPane(pane.block_id, new_bid, pane.label, cwd, cmd, warn)],
        warnings=warnings,
    )


def restore_session_snapshot(
    snap_row: Dict[str, Any],
    *,
    client: Optional[RexClient] = None,
    store: Optional[HistoryStore] = None,
    target_session: Optional[str] = None,
    resume_agents: bool = True,
    force_resume: bool = False,
    dry_run: bool = False,
) -> List[RestoreResult]:
    """Restore all missing tabs of a single session from a session_snapshots row."""
    rex = client or RexClient()
    db = store or HistoryStore()

    sess = SessionSnapshot.from_dict(json.loads(snap_row["state_json"]))
    if not sess.tabs:
        return []

    first_cwd = None
    if sess.tabs[0].panes:
        first_cwd = sess.tabs[0].panes[0].cwd

    session_id, session_label, temp_win = _resolve_target_session(
        rex,
        sess.session_id,
        sess.label,
        target_session_override=target_session,
        initial_cwd=first_cwd,
        dry_run=dry_run,
    )

    live_wids = set()
    live_labels = set()
    if not dry_run or not session_id.startswith("new-session:"):
        try:
            sview = rex.inspect_session(session_id)
            for w in sview.get("windows") or []:
                live_wids.add(w["window_id"])
                live_labels.add(w.get("label") or "")
        except RexError:
            pass

    live_agents = db.get_live_agent_sessions()
    results: List[RestoreResult] = []
    for tab in sess.tabs:
        if tab.window_id in live_wids or tab.label in live_labels:
            continue
        synthetic_row = {
            "window_id": tab.window_id,
            "session_id": session_id,
            "session_label": session_label,
            "label": tab.label,
            "layout_json": json.dumps(tab.to_dict()),
        }
        res = restore_tab(
            synthetic_row,
            client=rex,
            store=db,
            resume_agents=resume_agents,
            force_resume=force_resume,
            target_session=session_id,
            focus=False,
            dry_run=dry_run,
            _live_agents=live_agents,
        )
        results.append(res)

    if temp_win and results and not dry_run:
        try:
            rex.close_window(session_id, temp_win)
        except RexError:
            pass

    if not dry_run and results:
        rex.select_session_in_app(session_id)

    return results


def restore_session(
    session_row: Dict[str, Any],
    *,
    client: Optional[RexClient] = None,
    store: Optional[HistoryStore] = None,
    snapshot_id: Optional[int] = None,
    target_session: Optional[str] = None,
    resume_agents: bool = True,
    force_resume: bool = False,
    dry_run: bool = False,
) -> List[RestoreResult]:
    """Focus a live session, or restore a closed session (or a specific snapshot of any session)."""
    rex = client or RexClient()
    db = store or HistoryStore()

    if snapshot_id is None and not target_session:
        live = _find_live_session(rex, session_row["session_id"], session_row["label"])
        if live:
            sid = live["session_id"]
            if not dry_run:
                rex.select_session_in_app(sid)
                try:
                    sview = rex.inspect_session(sid)
                    active_wid = sview.get("active_window_id")
                    if active_wid:
                        rex.focus_window(sid, active_wid)
                except RexError:
                    pass
            return [
                RestoreResult(
                    action="dry_run" if dry_run else "focused",
                    session_id=sid,
                    session_label=live.get("label") or session_row["label"],
                    window_id="",
                    window_label="(active tab)",
                )
            ]

    chosen_snap_id = snapshot_id or session_row.get("last_snapshot_id")
    if not chosen_snap_id:
        return []
    snap_row = db.get_session_snapshot(int(chosen_snap_id))
    if not snap_row:
        return []

    return restore_session_snapshot(
        snap_row,
        client=rex,
        store=db,
        target_session=target_session,
        resume_agents=resume_agents,
        force_resume=force_resume,
        dry_run=dry_run,
    )
