from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rex_history.models import SessionSnapshot, TabSnapshot
from rex_history.store import HistoryStore

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"


def find_fzf_binary() -> Optional[str]:
    found = shutil.which("fzf")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/fzf", "/usr/local/bin/fzf"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def short_path(path: Optional[str]) -> str:
    if not path:
        return "-"
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~/" + path[len(home) + 1 :]
    return path


def format_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KB"
    return f"{num / (1024 * 1024):.2f} MB"


def format_local_time(iso_utc: Optional[str]) -> str:
    if not iso_utc:
        return "-"
    try:
        dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        local = dt.astimezone()
        secs = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        if secs < 60:
            rel = "just now"
        elif secs < 3600:
            rel = f"{secs // 60}m ago"
        elif secs < 86400:
            rel = f"{secs // 3600}h ago"
        else:
            rel = f"{secs // 86400}d ago"
        return f"{local.strftime('%Y-%m-%d %H:%M')} ({rel})"
    except ValueError:
        return iso_utc


def format_rel_short(iso_utc: Optional[str]) -> str:
    if not iso_utc:
        return "-"
    try:
        dt = datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        secs = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        if secs < 60:
            return "now"
        if secs < 3600:
            return f"{secs // 60}m"
        if secs < 86400:
            return f"{secs // 3600}h"
        return f"{secs // 86400}d"
    except ValueError:
        return iso_utc


def _render_layout_tree(
    node: Optional[Dict[str, Any]],
    labels: Dict[str, str],
    prefix: str = "",
    is_last: bool = True,
) -> List[str]:
    if not node:
        return []
    connector = "└─ " if is_last else "├─ "
    if node.get("block_id"):
        bid = str(node["block_id"])
        return [f"{prefix}{connector}{labels.get(bid, bid[-8:])}"]
    split = node.get("split")
    if not split:
        return []
    direction = split.get("direction", "horizontal")
    pct = round(float(split.get("ratio", 0.5)) * 100)
    header = f"{prefix}{connector}[{direction} {pct}%/{100 - pct}%]"
    child_prefix = prefix + ("   " if is_last else "│  ")
    lines = [header]
    lines.extend(_render_layout_tree(split.get("before"), labels, child_prefix, False))
    lines.extend(_render_layout_tree(split.get("after"), labels, child_prefix, True))
    return lines


def _render_session_body(sess: SessionSnapshot) -> List[str]:
    lines: List[str] = []
    for idx, tab in enumerate(sess.tabs, 1):
        lines.append(f"  {BOLD}{idx}. {tab.label}{RESET} ({len(tab.panes)}p)")
        for p in tab.panes:
            agent = f" {CYAN}[{p.agent.kind}]{RESET}" if p.agent and p.agent.kind else ""
            lines.append(f"     • {p.label}{agent}  {DIM}{short_path(p.cwd)}{RESET}")
            if p.agent and p.agent.resume_cmd:
                lines.append(f"       {MAGENTA}{p.agent.resume_cmd}{RESET}")
            if p.agent and p.agent.topic:
                lines.append(f"       {DIM}{p.agent.topic}{RESET}")
    return lines


def render_session_preview(store: HistoryStore, session_row: Dict[str, Any]) -> str:
    status = session_row["status"]
    badge = f"{GREEN}● LIVE{RESET}" if status == "live" else f"{YELLOW}○ CLOSED{RESET}"
    lines = [
        f"{BOLD}{BLUE}{session_row['label']}{RESET}  {badge}",
        f"{DIM}session_id: {session_row['session_id']}{RESET}",
        f"{DIM}first seen: {format_local_time(session_row.get('first_seen_at'))}{RESET}",
        f"{DIM}last seen:  {format_local_time(session_row.get('last_seen_at'))}{RESET}",
    ]
    if session_row.get("closed_at"):
        lines.append(f"{YELLOW}closed at:  {format_local_time(session_row.get('closed_at'))}{RESET}")

    snaps = store.list_session_snapshots(session_row["session_id"], limit=5)
    lines.append(f"{DIM}snapshots:  {len(snaps)} recent (Ctrl-H to pick an earlier snapshot){RESET}")

    snap_id = session_row.get("last_snapshot_id")
    snap_row = store.get_session_snapshot(int(snap_id)) if snap_id else None
    if snap_row:
        sess = SessionSnapshot.from_dict(json.loads(snap_row["state_json"]))
        lines.append("")
        lines.append(f"{BOLD}Last snapshot (#{snap_id}, {len(sess.tabs)} tabs):{RESET}")
        lines.extend(_render_session_body(sess))
    return "\n".join(lines)


def render_session_snapshot_preview(snap_row: Dict[str, Any]) -> str:
    sess = SessionSnapshot.from_dict(json.loads(snap_row["state_json"]))
    lines = [
        f"{BOLD}{BLUE}{sess.label}{RESET}  {DIM}Snapshot #{snap_row['id']}{RESET}",
        f"{DIM}captured:  {format_local_time(snap_row.get('captured_at'))}{RESET}",
        f"{DIM}verified:  {format_local_time(snap_row.get('last_verified_at'))}{RESET}",
        f"{DIM}counts:    {snap_row['tab_count']} tabs, {snap_row['pane_count']} panes{RESET}",
        "",
        f"{BOLD}Tabs in this snapshot:{RESET}",
    ]
    lines.extend(_render_session_body(sess))
    return "\n".join(lines)


def render_tab_preview(tab_row: Dict[str, Any]) -> str:
    tab = TabSnapshot.from_dict(json.loads(tab_row["layout_json"]))
    status = tab_row["status"]
    badge = f"{GREEN}● LIVE{RESET}" if status == "live" else f"{YELLOW}○ CLOSED{RESET}"

    lines = [
        f"{BOLD}{tab.session_label} › {tab.label}{RESET}  {badge}",
        f"{DIM}window_id:  {tab.window_id}{RESET}",
        f"{DIM}first seen: {format_local_time(tab_row.get('first_seen_at'))}{RESET}",
        f"{DIM}last seen:  {format_local_time(tab_row.get('last_seen_at'))}{RESET}",
    ]
    if tab_row.get("closed_at"):
        lines.append(f"{YELLOW}closed at:  {format_local_time(tab_row.get('closed_at'))}{RESET}")

    labels = {p.block_id: p.label for p in tab.panes}
    if tab.tiled_layout and len(tab.panes) > 1:
        lines.append("")
        lines.append(f"{BOLD}Layout ({len(tab.panes)} panes):{RESET}")
        lines.extend(_render_layout_tree(tab.tiled_layout, labels))

    lines.append("")
    lines.append(f"{BOLD}Panes:{RESET}")
    for idx, p in enumerate(tab.panes, 1):
        agent_badge = f" {CYAN}[{p.agent.kind}]{RESET}" if p.agent and p.agent.kind else ""
        lines.append(f"  {BOLD}{idx}. {p.label}{RESET}{agent_badge}")
        lines.append(f"     {DIM}cwd:{RESET} {short_path(p.cwd)}")
        if p.agent and p.agent.resume_cmd:
            lines.append(f"     {DIM}cmd:{RESET} {MAGENTA}{p.agent.resume_cmd}{RESET}")
        elif p.fg_process:
            lines.append(f"     {DIM}proc:{RESET} {p.fg_process}")
        if p.agent and p.agent.topic:
            lines.append(f"     {DIM}topic:{RESET} {p.agent.topic}")
        elif p.title:
            lines.append(f"     {DIM}title:{RESET} {p.title}")

    return "\n".join(lines)


def render_pane_preview(pane_row: Dict[str, Any]) -> str:
    status = pane_row["status"]
    badge = f"{GREEN}● LIVE{RESET}" if status == "live" else f"{YELLOW}○ CLOSED{RESET}"
    agent = pane_row.get("agent_kind")
    agent_badge = f" {CYAN}[{agent}]{RESET}" if agent else ""

    lines = [
        f"{BOLD}{pane_row['session_label']} › {pane_row['window_label']} › {pane_row['label']}{RESET}{agent_badge}  {badge}",
        f"{DIM}block_id:   {pane_row['block_id']}{RESET}",
        f"{DIM}cwd:        {short_path(pane_row.get('cwd'))}{RESET}",
        f"{DIM}first seen: {format_local_time(pane_row.get('first_seen_at'))}{RESET}",
        f"{DIM}last seen:  {format_local_time(pane_row.get('last_seen_at'))}{RESET}",
    ]
    if pane_row.get("closed_at"):
        lines.append(f"{YELLOW}closed at:  {format_local_time(pane_row.get('closed_at'))}{RESET}")
    if pane_row.get("resume_cmd"):
        lines.append("")
        lines.append(f"{BOLD}Resume command:{RESET}")
        lines.append(f"  {MAGENTA}{pane_row['resume_cmd']}{RESET}")
    if pane_row.get("agent_topic"):
        lines.append("")
        lines.append(f"{BOLD}Topic:{RESET}")
        lines.append(f"  {pane_row['agent_topic']}")
    elif pane_row.get("title"):
        lines.append(f"{DIM}title:      {pane_row['title']}{RESET}")
    if pane_row.get("fg_process"):
        lines.append(f"{DIM}process:    {pane_row['fg_process']}{RESET}")
    return "\n".join(lines)


def _self_preview_cmd(kind: str, db_path: Path) -> str:
    py = shlex.quote(sys.executable)
    db = shlex.quote(str(db_path))
    src_dir = str(Path(__file__).resolve().parent.parent)
    return f"PYTHONPATH={shlex.quote(src_dir)} {py} -m rex_history --db {db} _preview {kind} {{1}}"


def _run_fzf(
    lines: List[str],
    *,
    prompt: str,
    header: str,
    preview_cmd: str,
    expect_keys: str = "ctrl-s,ctrl-r",
) -> Tuple[Optional[str], Optional[str]]:
    fzf_bin = find_fzf_binary()
    if not fzf_bin:
        return _fallback_menu(lines, prompt)

    cmd = [
        fzf_bin,
        "--ansi",
        "--delimiter=\t",
        "--with-nth=2..",
        "--layout=reverse",
        "--border=rounded",
        f"--prompt={prompt}",
        f"--header={header}",
        f"--expect={expect_keys}",
        f"--preview={preview_cmd}",
        "--preview-window=right,52%,wrap,border-left",
    ]
    proc = subprocess.run(
        cmd,
        input="\n".join(lines) + "\n",
        text=True,
        stdout=subprocess.PIPE,
    )
    if proc.returncode not in (0, 1):
        return None, None
    out_lines = proc.stdout.splitlines()
    if len(out_lines) < 2:
        return None, None
    key = out_lines[0].strip()
    selected = out_lines[1].split("\t", 1)[0].strip()
    return key, selected


def _fallback_menu(lines: List[str], prompt: str) -> Tuple[Optional[str], Optional[str]]:
    print(f"\n{prompt}")
    items: List[Tuple[str, str]] = []
    for idx, line in enumerate(lines, 1):
        key_id, rest = line.split("\t", 1)
        items.append((key_id, rest))
        print(f"  {idx:2d}. {rest}")
    try:
        choice = input("\nEnter number (blank to cancel): ").strip()
    except (EOFError, KeyboardInterrupt):
        return None, None
    if not choice.isdigit():
        return None, None
    num = int(choice)
    if 1 <= num <= len(items):
        return "", items[num - 1][0]
    return None, None


def pick_session(
    store: HistoryStore, *, status: Optional[str] = None, limit: int = 200
) -> Tuple[Optional[str], Optional[str]]:
    sessions = store.list_sessions(status=status, limit=limit)
    if not sessions:
        return None, None

    lines: List[str] = []
    for s in sessions:
        is_live = s["status"] == "live"
        badge = f"{GREEN}● LIVE  {RESET}" if is_live else f"{YELLOW}○ CLOSED{RESET}"
        when = format_rel_short(s.get("closed_at") or s.get("last_seen_at"))
        counts = f"{s['tab_count']}t/{s['pane_count']}p"
        snaps = f"{s['snapshot_count']} snap"
        display = (
            f"{badge}  {BOLD}{BLUE}{s['label']:<18}{RESET}  "
            f"{DIM}{counts:<7} {snaps:<8} {when:<5}{RESET}  {DIM}{s['summary']}{RESET}"
        )
        lines.append(f"{s['session_id']}\t{display}")

    return _run_fzf(
        lines,
        prompt="rex-history session > ",
        header="Enter: focus/restore closed │ Ctrl-H: session snapshots │ Ctrl-S: shells only │ Ctrl-R: refresh",
        preview_cmd=_self_preview_cmd("session", store.db_path),
        expect_keys="ctrl-h,ctrl-s,ctrl-r",
    )


def pick_session_snapshot(
    store: HistoryStore, session_row: Dict[str, Any]
) -> Tuple[Optional[str], Optional[str]]:
    snaps = store.list_session_snapshots(session_row["session_id"])
    if not snaps:
        return None, None

    lines: List[str] = []
    for s in snaps:
        cap = format_local_time(s["captured_at"])
        counts = f"{s['tab_count']}t/{s['pane_count']}p"
        display = (
            f"{BOLD}#{s['id']:<4}{RESET}  {cap:<30}  "
            f"{DIM}{counts:<7}{RESET}  {DIM}{s['summary']}{RESET}"
        )
        lines.append(f"{s['id']}\t{display}")

    return _run_fzf(
        lines,
        prompt=f"rex-history {session_row['label']} snapshots > ",
        header="Enter: restore missing tabs (+resume) │ Ctrl-S: shells only │ Esc: back",
        preview_cmd=_self_preview_cmd("snapshot", store.db_path),
        expect_keys="ctrl-s",
    )


def pick_tab(
    store: HistoryStore,
    *,
    status: Optional[str] = None,
    session: Optional[str] = None,
    limit: int = 500,
) -> Tuple[Optional[str], Optional[str]]:
    tabs = store.list_tabs(status=status, session=session, limit=limit)
    if not tabs:
        return None, None

    lines: List[str] = []
    for t in tabs:
        is_live = t["status"] == "live"
        badge = f"{GREEN}● LIVE  {RESET}" if is_live else f"{YELLOW}○ CLOSED{RESET}"
        when = format_rel_short(t.get("closed_at") or t.get("last_seen_at"))
        panes_tag = f"{t['pane_count']}p"
        summary = t.get("summary") or ""
        display = (
            f"{badge}  {BLUE}{t['session_label']:<14}{RESET}  "
            f"{BOLD}{t['label']:<20}{RESET}  {DIM}{panes_tag:<3} {when:<5}{RESET}  {DIM}{summary}{RESET}"
        )
        lines.append(f"{t['window_id']}\t{display}")

    return _run_fzf(
        lines,
        prompt="rex-history tab > ",
        header="Enter: focus/reopen+resume │ Ctrl-S: shells only │ Ctrl-R: refresh │ Esc: quit",
        preview_cmd=_self_preview_cmd("tab", store.db_path),
        expect_keys="ctrl-s,ctrl-r",
    )


def pick_pane(
    store: HistoryStore,
    *,
    status: Optional[str] = None,
    session: Optional[str] = None,
    limit: int = 500,
) -> Tuple[Optional[str], Optional[str]]:
    panes = store.list_panes(status=status, session=session, limit=limit)
    if not panes:
        return None, None

    lines: List[str] = []
    for p in panes:
        is_live = p["status"] == "live"
        badge = f"{GREEN}● LIVE  {RESET}" if is_live else f"{YELLOW}○ CLOSED{RESET}"
        when = format_rel_short(p.get("closed_at") or p.get("last_seen_at"))
        agent = f"{CYAN}[{p['agent_kind']}]{RESET}" if p.get("agent_kind") else f"{DIM}[shell]{RESET}"
        topic = p.get("agent_topic") or short_path(p.get("cwd"))
        display = (
            f"{badge}  {BLUE}{p['session_label']}{RESET} › {p['window_label']} › "
            f"{BOLD}{p['label']}{RESET}  {agent}  {DIM}{when:<4} {topic}{RESET}"
        )
        lines.append(f"{p['block_id']}\t{display}")

    return _run_fzf(
        lines,
        prompt="rex-history pane > ",
        header="Enter: focus/reopen │ Ctrl-V: reopen as split │ Ctrl-S: shell only │ Ctrl-R: refresh",
        preview_cmd=_self_preview_cmd("pane", store.db_path),
        expect_keys="ctrl-v,ctrl-s,ctrl-r",
    )
