from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from rex_history.picker import (
    format_bytes,
    format_local_time,
    format_rel_short,
    pick_pane,
    pick_session,
    pick_session_snapshot,
    pick_tab,
    render_pane_preview,
    render_session_preview,
    render_session_snapshot_preview,
    render_tab_preview,
    short_path,
)
from rex_history.recorder import record_now
from rex_history.restore import (
    RestoreResult,
    restore_pane,
    restore_session,
    restore_session_snapshot,
    restore_tab,
)
from rex_history.rex_client import RexError
from rex_history.store import HistoryStore


def _print_restore_result(res: RestoreResult) -> None:
    if res.action == "focused":
        print(f"Focused live: {res.session_label} › {res.window_label}")
        return
    prefix = "[dry-run] Would reopen" if res.action == "dry_run" else "Reopened"
    print(f"{prefix}: {res.session_label} › {res.window_label} ({len(res.panes)} panes)")
    for p in res.panes:
        extra = f" → {p.resumed_cmd}" if p.resumed_cmd else ""
        print(f"  • {p.label} ({short_path(p.cwd)}){extra}")
    for w in res.warnings:
        print(f"  ⚠ {w}", file=sys.stderr)


def _ensure_fresh_snapshot(store: HistoryStore, *, skip_refresh: bool = False) -> None:
    if skip_refresh:
        return
    try:
        record_now(store=store)
    except RexError:
        pass


def _cmd_save(store: HistoryStore, args: argparse.Namespace) -> int:
    try:
        res = record_now(store=store)
    except RexError as exc:
        if not args.quiet:
            print(f"rex-history: {exc}", file=sys.stderr)
        return 1

    if res is None:
        if not args.quiet:
            print("Skipped: another rex-history save is already running.")
        return 0

    if args.json:
        print(json.dumps(res.__dict__, indent=2))
    elif not args.quiet:
        state = f"{res.new_snapshots} new snapshot(s)" if res.new_snapshots else "unchanged (verified)"
        extras: List[str] = []
        if res.newly_closed_sessions or res.newly_closed_tabs or res.newly_closed_panes:
            extras.append(
                f"closed: {res.newly_closed_sessions}s/{res.newly_closed_tabs}t/{res.newly_closed_panes}p"
            )
        if res.pruned_snapshots or res.pruned_closed_items:
            extras.append(f"pruned: {res.pruned_snapshots} snaps, {res.pruned_closed_items} old items")
        suffix = f" ({'; '.join(extras)})" if extras else ""
        print(
            f"Saved ({state}): {res.sessions} sessions, {res.tabs} tabs, {res.panes} panes{suffix}"
        )
    return 0


def _cmd_session(store: HistoryStore, args: argparse.Namespace) -> int:
    _ensure_fresh_snapshot(store, skip_refresh=args.no_refresh)

    # Direct session history mode: `rex-history session <name> --history`
    if args.name:
        srow = store.get_session(args.name)
        if not srow:
            print(f"Session not found: {args.name}", file=sys.stderr)
            return 1
        if args.history:
            key, snap_id_str = pick_session_snapshot(store, srow)
            if snap_id_str is None:
                return 0
            snap_row = store.get_session_snapshot(int(snap_id_str))
            if not snap_row:
                return 1
            results = restore_session_snapshot(
                snap_row,
                store=store,
                target_session=args.target_session,
                resume_agents=(key != "ctrl-s") and (not args.no_resume),
                force_resume=args.force_resume,
                dry_run=args.dry_run,
            )
            if not results:
                print(f"All tabs from snapshot #{snap_id_str} are already open.")
            for r in results:
                _print_restore_result(r)
            return 0
        results = restore_session(
            srow,
            store=store,
            target_session=args.target_session,
            resume_agents=not args.no_resume,
            force_resume=args.force_resume,
            dry_run=args.dry_run,
        )
        for r in results:
            _print_restore_result(r)
        return 0

    while True:
        key, sid = pick_session(store, status=args.status, limit=args.limit)
        if sid is None:
            return 0
        if key == "ctrl-r":
            _ensure_fresh_snapshot(store, skip_refresh=False)
            continue
        srow = store.get_session(sid)
        if not srow:
            print(f"Session not found: {sid}", file=sys.stderr)
            return 1
        if key == "ctrl-h" or args.history:
            skey, snap_id_str = pick_session_snapshot(store, srow)
            if snap_id_str is None:
                continue
            snap_row = store.get_session_snapshot(int(snap_id_str))
            if not snap_row:
                continue
            results = restore_session_snapshot(
                snap_row,
                store=store,
                target_session=args.target_session,
                resume_agents=(skey != "ctrl-s") and (not args.no_resume),
                force_resume=args.force_resume,
                dry_run=args.dry_run,
            )
            if not results:
                print(f"All tabs from snapshot #{snap_id_str} are already open.")
            for r in results:
                _print_restore_result(r)
            return 0

        results = restore_session(
            srow,
            store=store,
            target_session=args.target_session,
            resume_agents=(key != "ctrl-s") and (not args.no_resume),
            force_resume=args.force_resume,
            dry_run=args.dry_run,
        )
        if not results:
            print(f"Nothing to restore for session '{srow['label']}'.")
        for r in results:
            _print_restore_result(r)
        return 0


def _cmd_tab(store: HistoryStore, args: argparse.Namespace) -> int:
    _ensure_fresh_snapshot(store, skip_refresh=args.no_refresh)
    while True:
        key, wid = pick_tab(store, status=args.status, session=args.session, limit=args.limit)
        if wid is None:
            return 0
        if key == "ctrl-r":
            _ensure_fresh_snapshot(store, skip_refresh=False)
            continue
        tab_row = store.get_tab(wid)
        if not tab_row:
            print(f"Tab not found: {wid}", file=sys.stderr)
            return 1
        res = restore_tab(
            tab_row,
            store=store,
            resume_agents=(key != "ctrl-s") and (not args.no_resume),
            force_resume=args.force_resume,
            target_session=args.target_session,
            dry_run=args.dry_run,
        )
        _print_restore_result(res)
        return 0


def _cmd_pane(store: HistoryStore, args: argparse.Namespace) -> int:
    _ensure_fresh_snapshot(store, skip_refresh=args.no_refresh)
    while True:
        key, bid = pick_pane(store, status=args.status, session=args.session, limit=args.limit)
        if bid is None:
            return 0
        if key == "ctrl-r":
            _ensure_fresh_snapshot(store, skip_refresh=False)
            continue
        pane_row = store.get_pane(bid)
        if not pane_row:
            print(f"Pane not found: {bid}", file=sys.stderr)
            return 1
        res = restore_pane(
            pane_row,
            store=store,
            resume_agents=(key != "ctrl-s") and (not args.no_resume),
            force_resume=args.force_resume,
            target_session=args.target_session,
            as_split=args.as_split or (key == "ctrl-v"),
            dry_run=args.dry_run,
        )
        _print_restore_result(res)
        return 0


def _cmd_list(store: HistoryStore, args: argparse.Namespace) -> int:
    if not args.no_refresh:
        _ensure_fresh_snapshot(store)
    status = "closed" if args.closed else ("live" if args.live else None)
    kind = args.kind.rstrip("s")  # normalize session(s) / tab(s) / pane(s)

    if kind == "session":
        rows = store.list_sessions(status=status, limit=args.limit)
        if args.json:
            print(json.dumps(rows, indent=2))
            return 0
        if not rows:
            print("No sessions recorded yet. Run `rex-history save`.")
            return 0
        print(f"{'STATUS':<7} {'SESSION':<18} {'TABS':>4} {'PANES':>5} {'SNAPS':>5} {'AGE':<5} {'ID':<10} TABS_SUMMARY")
        for r in rows:
            age = format_rel_short(r.get("closed_at") or r.get("last_seen_at"))
            print(
                f"{r['status']:<7} {r['label'][:18]:<18} {r['tab_count']:>4} {r['pane_count']:>5} "
                f"{r['snapshot_count']:>5} {age:<5} {r['session_id'][-8:]:<10} {r['summary']}"
            )
        return 0

    if kind == "pane":
        rows = store.list_panes(status=status, session=args.session, limit=args.limit)
        if args.json:
            print(json.dumps(rows, indent=2))
            return 0
        if not rows:
            print("No panes recorded.")
            return 0
        print(f"{'STATUS':<7} {'SESSION':<14} {'TAB':<18} {'PANE':<22} {'AGENT':<7} {'AGE':<5} {'ID':<10}")
        for r in rows:
            age = format_rel_short(r.get("closed_at") or r.get("last_seen_at"))
            agent = r.get("agent_kind") or "shell"
            print(
                f"{r['status']:<7} {r['session_label'][:14]:<14} {r['window_label'][:18]:<18} "
                f"{r['label'][:22]:<22} {agent:<7} {age:<5} {r['block_id'][-8:]}"
            )
        return 0

    rows = store.list_tabs(status=status, session=args.session, limit=args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No tabs recorded yet. Run `rex-history save`.")
        return 0
    print(f"{'STATUS':<7} {'SESSION':<14} {'TAB':<20} {'PANES':>5} {'AGE':<5} {'ID':<10} SUMMARY")
    for r in rows:
        age = format_rel_short(r.get("closed_at") or r.get("last_seen_at"))
        print(
            f"{r['status']:<7} {r['session_label'][:14]:<14} {r['label'][:20]:<20} "
            f"{r['pane_count']:>5} {age:<5} {r['window_id'][-8:]:<10} {r['summary']}"
        )
    return 0


def _cmd_restore(store: HistoryStore, args: argparse.Namespace) -> int:
    ref = args.target
    if ref.startswith("#") or ref.startswith("snap:"):
        sid = int(ref.replace("snap:", "").lstrip("#"))
        snap = store.get_session_snapshot(sid)
        if not snap:
            print(f"Session snapshot #{sid} not found.", file=sys.stderr)
            return 1
        results = restore_session_snapshot(
            snap,
            store=store,
            target_session=args.target_session,
            resume_agents=not args.no_resume,
            force_resume=args.force_resume,
            dry_run=args.dry_run,
        )
        if not results:
            print(f"All tabs from snapshot #{sid} are already open.")
        for res in results:
            _print_restore_result(res)
        return 0

    srow = store.get_session(ref)
    if srow:
        results = restore_session(
            srow,
            store=store,
            target_session=args.target_session,
            resume_agents=not args.no_resume,
            force_resume=args.force_resume,
            dry_run=args.dry_run,
        )
        for res in results:
            _print_restore_result(res)
        return 0

    tab = store.get_tab(ref)
    if tab:
        res = restore_tab(
            tab,
            store=store,
            resume_agents=not args.no_resume,
            force_resume=args.force_resume,
            target_session=args.target_session,
            dry_run=args.dry_run,
        )
        _print_restore_result(res)
        return 0

    pane = store.get_pane(ref)
    if pane:
        res = restore_pane(
            pane,
            store=store,
            resume_agents=not args.no_resume,
            force_resume=args.force_resume,
            target_session=args.target_session,
            as_split=args.as_split,
            dry_run=args.dry_run,
        )
        _print_restore_result(res)
        return 0

    print(f"Could not find session, tab, pane, or snapshot matching: {ref}", file=sys.stderr)
    return 1


def _cmd_status(store: HistoryStore, args: argparse.Namespace) -> int:
    stats = store.get_stats()
    launchd_status = "not installed"
    plist = Path.home() / "Library/LaunchAgents/com.rex-history.recorder.plist"
    if plist.exists():
        proc = subprocess.run(
            ["/bin/launchctl", "list", "com.rex-history.recorder"],
            capture_output=True,
            text=True,
        )
        launchd_status = "loaded" if proc.returncode == 0 else "installed (not loaded)"
    stats["launchd"] = launchd_status

    if args.json:
        print(json.dumps(stats, indent=2))
        return 0

    ret = f"{stats['retention_days']}d" if stats["retention_days"] else "forever"
    print(f"DB:              {stats['db_path']} ({format_bytes(stats['db_bytes'])}, WAL {format_bytes(stats['wal_bytes'])})")
    print(f"Limits:          max {stats['max_snapshots_per_session']} snapshots/session, closed retention {ret}")
    print(f"LaunchAgent:     {stats['launchd']}")
    print(f"Snapshots:       {stats['snapshots']} per-session checkpoint(s)")
    print(f"Last captured:   {format_local_time(stats['latest_captured_at'])}")
    print(f"Last verified:   {format_local_time(stats['latest_verified_at'])}")
    print(f"Sessions:        {stats['live_sessions']} live, {stats['closed_sessions']} closed")
    print(f"Tabs:            {stats['live_tabs']} live, {stats['closed_tabs']} closed")
    print(f"Panes:           {stats['live_panes']} live, {stats['closed_panes']} closed")
    return 0


def _tsv_clean(value: Optional[str], max_len: int = 120) -> str:
    text = " ".join((value or "").replace("\t", " ").split())
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _cmd_rex_items(store: HistoryStore, args: argparse.Namespace) -> int:
    """Output TSV rows (id, title, subtitle, detail, icon) for Rex native rex.ui.pick."""
    if not args.no_refresh:
        _ensure_fresh_snapshot(store)

    kind = args.kind
    rows_out: List[str] = []

    if kind == "session":
        for s in store.list_sessions(limit=200):
            is_live = s["status"] == "live"
            when = format_rel_short(s.get("closed_at") or s.get("last_seen_at"))
            detail = f"{'LIVE' if is_live else 'CLOSED'} · {s['tab_count']}t/{s['pane_count']}p · {when}"
            icon = "terminal" if is_live else "clock"
            rows_out.append(
                "\t".join(
                    [
                        s["session_id"],
                        _tsv_clean(s["label"]),
                        _tsv_clean(s.get("summary") or f"{s['snapshot_count']} snapshots"),
                        detail,
                        icon,
                    ]
                )
            )
    elif kind == "snapshots":
        if not args.target:
            return 1
        srow = store.get_session(args.target)
        if not srow:
            return 1
        for snap in store.list_session_snapshots(srow["session_id"]):
            rows_out.append(
                "\t".join(
                    [
                        f"#{snap['id']}",
                        f"Snapshot #{snap['id']} · {format_local_time(snap['captured_at'])}",
                        _tsv_clean(snap.get("summary") or ""),
                        f"{snap['tab_count']}t/{snap['pane_count']}p",
                        "clock",
                    ]
                )
            )
    elif kind in ("tab", "closed-tabs"):
        status = "closed" if kind == "closed-tabs" else None
        for t in store.list_tabs(status=status, limit=300):
            is_live = t["status"] == "live"
            when = format_rel_short(t.get("closed_at") or t.get("last_seen_at"))
            detail = f"{'LIVE' if is_live else 'CLOSED'} · {t['pane_count']}p · {when}"
            icon = "terminal" if is_live else "clock"
            rows_out.append(
                "\t".join(
                    [
                        t["window_id"],
                        _tsv_clean(f"{t['session_label']} › {t['label']}"),
                        _tsv_clean(t.get("summary") or ""),
                        detail,
                        icon,
                    ]
                )
            )
    elif kind == "pane":
        for p in store.list_panes(limit=300):
            is_live = p["status"] == "live"
            when = format_rel_short(p.get("closed_at") or p.get("last_seen_at"))
            agent = p.get("agent_kind") or "shell"
            detail = f"{'LIVE' if is_live else 'CLOSED'} · {agent} · {when}"
            icon = "code" if p.get("agent_kind") else ("terminal" if is_live else "clock")
            sub = p.get("agent_topic") or short_path(p.get("cwd"))
            rows_out.append(
                "\t".join(
                    [
                        p["block_id"],
                        _tsv_clean(f"{p['session_label']} › {p['window_label']} › {p['label']}"),
                        _tsv_clean(sub),
                        detail,
                        icon,
                    ]
                )
            )

    if rows_out:
        print("\n".join(rows_out))
    return 0


def _cmd_preview(store: HistoryStore, args: argparse.Namespace) -> int:
    if args.kind == "session":
        row = store.get_session(args.target)
        print(render_session_preview(store, row) if row else f"Session not found: {args.target}")
        return 0
    if args.kind == "snapshot":
        try:
            row = store.get_session_snapshot(int(args.target))
        except ValueError:
            row = None
        print(render_session_snapshot_preview(row) if row else f"Snapshot not found: {args.target}")
        return 0
    if args.kind == "tab":
        row = store.get_tab(args.target)
        print(render_tab_preview(row) if row else f"Tab not found: {args.target}")
        return 0
    if args.kind == "pane":
        row = store.get_pane(args.target)
        print(render_pane_preview(row) if row else f"Pane not found: {args.target}")
        return 0
    return 1


def _add_common_picker_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--closed", action="store_true", help="Show closed entries only")
    p.add_argument("--live", action="store_true", help="Show live entries only")
    p.add_argument("--target-session", default=None, help="Restore into this target session")
    p.add_argument("--no-resume", action="store_true", help="Reopen as plain shells only")
    p.add_argument("--force-resume", action="store_true", help="Resume even if agent session is live")
    p.add_argument("--no-refresh", action="store_true", help="Read DB without querying live Rex first")
    p.add_argument("--dry-run", action="store_true", help="Preview restore actions without changing Rex")
    p.add_argument("--limit", type=int, default=500, help="Max rows to load into picker")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rex-history",
        description="Durable session, tab, and pane history + interactive picker for Rex",
    )
    parser.add_argument("--db", type=Path, default=None, help="Path to SQLite history DB")
    sub = parser.add_subparsers(dest="command")

    # 1. session
    p_sess = sub.add_parser("session", aliases=["sessions"], help="Pick/restore a whole session (last snapshot before close, or Ctrl-H for earlier snapshots)")
    p_sess.add_argument("name", nargs="?", default=None, help="Optional session label or ID to restore directly")
    p_sess.add_argument("--history", action="store_true", help="Pick an earlier snapshot of the session")
    _add_common_picker_flags(p_sess)

    # 2. tab (default)
    p_tab = sub.add_parser("tab", aliases=["tabs", "pick"], help="Pick/restore a whole tab (default)")
    p_tab.add_argument("-s", "--session", default=None, help="Filter by session label or ID")
    _add_common_picker_flags(p_tab)

    # 3. pane
    p_pane = sub.add_parser("pane", aliases=["panes"], help="Pick/restore a single pane")
    p_pane.add_argument("-s", "--session", default=None, help="Filter by session label or ID")
    p_pane.add_argument("--split", dest="as_split", action="store_true", help="Reopen closed pane as a right-split beside current pane")
    _add_common_picker_flags(p_pane)

    # Helpers
    p_save = sub.add_parser("save", aliases=["record"], help="Record a snapshot of all live Rex sessions now")
    p_save.add_argument("--quiet", "-q", action="store_true", help="Suppress normal output")
    p_save.add_argument("--json", action="store_true", help="Output result as JSON")

    p_list = sub.add_parser("list", aliases=["ls"], help="Non-interactive table/JSON listing")
    p_list.add_argument("kind", nargs="?", choices=("session", "sessions", "tab", "tabs", "pane", "panes"), default="tab")
    p_list.add_argument("--closed", action="store_true", help="Show closed entries only")
    p_list.add_argument("--live", action="store_true", help="Show live entries only")
    p_list.add_argument("-s", "--session", default=None, help="Filter by session label or ID")
    p_list.add_argument("--limit", type=int, default=200, help="Max rows to display")
    p_list.add_argument("--no-refresh", action="store_true", help="Read DB without querying live Rex")
    p_list.add_argument("--json", action="store_true", help="Output as JSON")

    p_restore = sub.add_parser("restore", aliases=["open"], help="Restore/focus a session, tab, pane, or #snapshot directly")
    p_restore.add_argument("target", help="Session name/ID, window ID/suffix, block ID/suffix, or #snapshot_id")
    p_restore.add_argument("--target-session", default=None, help="Reopen into this target session")
    p_restore.add_argument("--split", dest="as_split", action="store_true", help="Reopen pane as split beside current pane")
    p_restore.add_argument("--no-resume", action="store_true", help="Reopen as shells only")
    p_restore.add_argument("--force-resume", action="store_true", help="Resume even if agent session is live")
    p_restore.add_argument("--dry-run", action="store_true", help="Show what would happen without changing Rex")

    p_status = sub.add_parser("status", help="Show DB size, retention limits, and LaunchAgent status")
    p_status.add_argument("--json", action="store_true", help="Output as JSON")

    p_prev = sub.add_parser("_preview", help=argparse.SUPPRESS)
    p_prev.add_argument("kind", choices=("session", "snapshot", "tab", "pane"))
    p_prev.add_argument("target")

    p_items = sub.add_parser("_rex-items", help=argparse.SUPPRESS)
    p_items.add_argument("kind", choices=("session", "snapshots", "tab", "closed-tabs", "pane"))
    p_items.add_argument("target", nargs="?", default=None)
    p_items.add_argument("--no-refresh", action="store_true")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    store = HistoryStore(args.db)

    cmd = args.command
    if cmd is None:
        default_args = argparse.Namespace(
            status=None,
            session=None,
            target_session=None,
            no_resume=False,
            force_resume=False,
            no_refresh=False,
            dry_run=False,
            limit=500,
        )
        return _cmd_tab(store, default_args)

    if cmd in ("session", "sessions"):
        args.status = "closed" if args.closed else ("live" if args.live else None)
        return _cmd_session(store, args)
    if cmd in ("tab", "tabs", "pick"):
        args.status = "closed" if args.closed else ("live" if args.live else None)
        return _cmd_tab(store, args)
    if cmd in ("pane", "panes"):
        args.status = "closed" if args.closed else ("live" if args.live else None)
        return _cmd_pane(store, args)
    if cmd in ("save", "record"):
        return _cmd_save(store, args)
    if cmd in ("list", "ls"):
        return _cmd_list(store, args)
    if cmd in ("restore", "open"):
        return _cmd_restore(store, args)
    if cmd == "status":
        return _cmd_status(store, args)
    if cmd == "_preview":
        return _cmd_preview(store, args)
    if cmd == "_rex-items":
        return _cmd_rex_items(store, args)

    parser.print_help()
    return 1
