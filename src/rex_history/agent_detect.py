from __future__ import annotations

import glob
import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from rex_history.models import AgentInfo

UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
AGY_BRAIN_RE = re.compile(
    r"/\.gemini/antigravity-cli/brain/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:/|$)"
)
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)

# Bounded I/O caps so topic extraction stays O(1) memory even on 500MB+ transcripts
MAX_HEAD_BYTES = 65536
MAX_TAIL_BYTES = 65536
MAX_SCAN_LINES = 80

KNOWN_AGENT_NAMES = {
    "claude",
    "codex",
    "antigravity",
    "agy",
    "pi",
    "opencode",
    "gemini",
    "kiro-cli",
}


def _normalize_program_name(raw: str) -> str:
    base = os.path.basename(raw or "").lower()
    if base in ("antigravity", "agy"):
        return "agy"
    if base in ("claude", "codex", "pi"):
        return base
    return base


def _extract_flag_value(tokens: List[str], flags: Tuple[str, ...]) -> Optional[str]:
    for i, tok in enumerate(tokens):
        for flag in flags:
            if tok.startswith(flag + "="):
                return tok.split("=", 1)[1].strip() or None
            if tok == flag and i + 1 < len(tokens):
                return tokens[i + 1].strip() or None
    return None


def _normalize_resume_command(program: str, command: List[str]) -> Tuple[str, Optional[str], str]:
    """Return (agent_kind, session_id, normalized_shell_cmd)."""
    kind = _normalize_program_name(program or (command[0] if command else ""))
    tokens = list(command)
    if tokens:
        first_base = _normalize_program_name(tokens[0])
        if first_base in ("claude", "codex", "agy", "pi"):
            tokens[0] = first_base

    session_id: Optional[str] = None
    if kind == "claude":
        session_id = _extract_flag_value(tokens, ("--resume", "-r"))
    elif kind == "codex":
        for i, tok in enumerate(tokens):
            if tok == "resume" and i + 1 < len(tokens):
                cand = tokens[i + 1]
                if UUID_RE.fullmatch(cand):
                    session_id = cand
                    break
    elif kind == "agy":
        session_id = _extract_flag_value(tokens, ("--conversation", "--resume", "-r"))
    else:
        for tok in tokens[1:]:
            m = UUID_RE.search(tok)
            if m:
                session_id = m.group(0)
                break

    cmd_str = " ".join(shlex.quote(t) for t in tokens) if tokens else ""
    return kind, session_id, cmd_str


def _is_antigravity_process(fg: Dict[str, Any]) -> bool:
    for field in ("name", "argv0", "path", "invoked_path"):
        val = (fg.get(field) or "").lower()
        if "antigravity" in val or os.path.basename(val) == "agy":
            return True
    return False


def _is_candidate_agent_process(fg: Dict[str, Any]) -> bool:
    if _is_antigravity_process(fg):
        return True
    for field in ("name", "argv0", "path", "invoked_path"):
        base = os.path.basename((fg.get(field) or "").lower())
        if base in KNOWN_AGENT_NAMES:
            return True
    return False


def read_ps_args(pid: int) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if proc.returncode == 0:
            return proc.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None


def read_lsof_paths(pid: int) -> List[str]:
    """List open file paths for a single PID with -nP (no DNS/port lookups; ~25ms)."""
    lsof_bin = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof"
    try:
        proc = subprocess.run(
            [lsof_bin, "-nP", "-Fn", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if proc.returncode != 0:
            return []
        return [line[1:] for line in proc.stdout.splitlines() if line.startswith("n") and len(line) > 1]
    except (OSError, subprocess.TimeoutExpired):
        return []


def detect_agent(
    process_info: Optional[Dict[str, Any]],
    resume_records: Optional[Dict[str, Any]],
    *,
    ps_args: Optional[str] = None,
    lsof_paths: Optional[Iterable[str]] = None,
    probe_system: bool = True,
) -> Optional[AgentInfo]:
    """Deterministically detect the running agent CLI and its exact resume command."""
    records = (resume_records or {}).get("records") or []
    if records:
        chosen = next((r for r in records if r.get("chosen")), records[-1])
        cmd = chosen.get("command") or chosen.get("reported_command") or []
        if cmd:
            kind, sid, cmd_str = _normalize_resume_command(
                chosen.get("program", ""), list(cmd)
            )
            return AgentInfo(
                kind=kind,
                session_id=sid,
                resume_cmd=cmd_str,
                source="resume_records",
            )

    fg = (process_info or {}).get("foreground") or {}
    if not fg or not _is_candidate_agent_process(fg):
        return None

    pid = fg.get("pid")
    if ps_args is None and probe_system and isinstance(pid, int):
        ps_args = read_ps_args(pid)

    tokens: List[str] = []
    if ps_args:
        try:
            tokens = shlex.split(ps_args)
        except ValueError:
            tokens = ps_args.split()

    # Antigravity (agy)
    if _is_antigravity_process(fg):
        cid = _extract_flag_value(tokens, ("--conversation", "--resume", "-r"))
        if cid:
            return AgentInfo(
                kind="agy",
                session_id=cid,
                resume_cmd=f"agy --conversation={cid}",
                source="ps_args",
            )
        if lsof_paths is None and probe_system and isinstance(pid, int):
            lsof_paths = read_lsof_paths(pid)
        for path in lsof_paths or ():
            m = AGY_BRAIN_RE.search(path)
            if m:
                cid = m.group(1)
                return AgentInfo(
                    kind="agy",
                    session_id=cid,
                    resume_cmd=f"agy --conversation={cid}",
                    source="lsof",
                )
        return AgentInfo(kind="agy", session_id=None, resume_cmd="agy", source="process")

    # Fallback ps_args parsing for Claude / Codex when resume_records is empty
    if tokens:
        base = _normalize_program_name(tokens[0])
        if base == "claude":
            sid = _extract_flag_value(tokens, ("--resume", "-r"))
            if sid:
                return AgentInfo(
                    kind="claude",
                    session_id=sid,
                    resume_cmd=f"claude --resume {shlex.quote(sid)}",
                    source="ps_args",
                )
            return AgentInfo(kind="claude", resume_cmd="claude", source="process")
        if base == "codex":
            kind, sid, _ = _normalize_resume_command("codex", tokens)
            if sid:
                return AgentInfo(
                    kind=kind,
                    session_id=sid,
                    resume_cmd=f"codex resume {shlex.quote(sid)}",
                    source="ps_args",
                )
            return AgentInfo(kind="codex", resume_cmd="codex", source="process")

    return None


def _clean_snippet(text: str, max_len: int = 88) -> str:
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _read_head_lines(path: Path, max_bytes: int = MAX_HEAD_BYTES, max_lines: int = MAX_SCAN_LINES) -> List[str]:
    try:
        with path.open("rb") as fh:
            chunk = fh.read(max_bytes)
        return chunk.decode("utf-8", errors="ignore").splitlines()[:max_lines]
    except OSError:
        return []


def _read_tail_lines(path: Path, max_bytes: int = MAX_TAIL_BYTES) -> List[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                # Discard partial leading line
                fh.readline()
            chunk = fh.read(max_bytes)
        return chunk.decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return []


def extract_topic(
    agent_kind: Optional[str],
    session_id: Optional[str],
    cwd: Optional[str] = None,
    *,
    home_dir: Optional[Path] = None,
) -> Optional[str]:
    """Read a short topic snippet in O(1) bounded RAM (<= 128 KB max)."""
    if not agent_kind or not session_id:
        return None
    home = home_dir or Path.home()

    if agent_kind == "agy":
        tpath = (
            home
            / ".gemini/antigravity-cli/brain"
            / session_id
            / ".system_generated/logs/transcript.jsonl"
        )
        if not tpath.is_file():
            return None
        for line in _read_head_lines(tpath):
            if '"USER_EXPLICIT"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "USER_INPUT":
                content = obj.get("content") or ""
                m = USER_REQ_RE.search(content)
                snippet = _clean_snippet(m.group(1) if m else content)
                if snippet:
                    return snippet
        return None

    if agent_kind == "claude":
        target: Optional[Path] = None
        if cwd:
            p = home / ".claude/projects" / cwd.replace("/", "-") / f"{session_id}.jsonl"
            if p.is_file():
                target = p
        if target is None:
            for hit in glob.iglob(str(home / ".claude/projects/*" / f"{session_id}.jsonl")):
                target = Path(hit)
                break
        if target is None:
            return None

        # Prefer title near the end of the transcript (O(1) tail seek)
        title: Optional[str] = None
        for line in reversed(_read_tail_lines(target)):
            if '"custom-title"' in line or '"ai-title"' in line:
                try:
                    d = json.loads(line)
                    t = d.get("customTitle") or d.get("aiTitle")
                    if t:
                        title = _clean_snippet(str(t))
                        break
                except json.JSONDecodeError:
                    continue
        if title:
            return title

        # Fallback: first user prompt in bounded head
        for line in _read_head_lines(target):
            if '"role":"user"' not in line:
                continue
            try:
                d = json.loads(line)
                msg = (d.get("message") or {}).get("content")
                if isinstance(msg, str) and not msg.lstrip().startswith("<"):
                    snippet = _clean_snippet(msg)
                    if snippet:
                        return snippet
            except json.JSONDecodeError:
                continue
        return None

    if agent_kind == "codex":
        pattern = str(home / ".codex/sessions" / "**" / f"*{session_id}*.jsonl")
        target = None
        for hit in glob.iglob(pattern, recursive=True):
            target = Path(hit)
            break
        if target is None:
            return None
        for line in _read_head_lines(target):
            if '"response_item"' not in line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = d.get("payload") or {}
            if payload.get("role") == "user":
                for item in payload.get("content") or []:
                    text = item.get("text") or ""
                    if text and not text.lstrip().startswith(("#", "<")):
                        return _clean_snippet(text)
        return None

    return None
