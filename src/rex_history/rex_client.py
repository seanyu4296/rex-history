from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

STABLE_REX_PATH = (
    Path.home()
    / "Library/Application Support/com.superlogical.rex/RexServer/Versions/Current"
    / "Rex Server.app/Contents/MacOS/rex"
)


class RexError(RuntimeError):
    """Raised when a rex CLI invocation fails."""


def find_rex_binary() -> str:
    env_bin = os.environ.get("REX_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("rex")
    if found:
        return found
    if STABLE_REX_PATH.is_file() and os.access(str(STABLE_REX_PATH), os.X_OK):
        return str(STABLE_REX_PATH)
    raise RexError(
        "Could not locate the `rex` CLI binary. Set REX_BIN or add Rex to PATH."
    )


class RexClient:
    """Thin wrapper around the `rex` CLI binary."""

    def __init__(self, rex_bin: Optional[str] = None, timeout: float = 10.0) -> None:
        self.rex_bin = rex_bin or find_rex_binary()
        self.timeout = timeout

    def _run(self, args: List[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [self.rex_bin, "--autostart=false", *args]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise RexError(f"rex command timed out: {' '.join(args)}") from exc
        except OSError as exc:
            raise RexError(f"failed to execute rex: {exc}") from exc

        if check and proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RexError(f"rex {' '.join(args)} failed (exit {proc.returncode}): {err}")
        return proc

    def _run_json(self, args: List[str]) -> Any:
        proc = self._run(args, check=True)
        out = proc.stdout.strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise RexError(f"invalid JSON from rex {' '.join(args)}: {out[:200]}") from exc

    def list_sessions(self) -> List[Dict[str, Any]]:
        data = self._run_json(["ls", "--json"])
        return list(data.get("sessions") or [])

    def inspect_session(self, session_id: str) -> Dict[str, Any]:
        return self._run_json(["session", "inspect", session_id, "--json"])

    def block_call(
        self,
        session_id: str,
        block_id: str,
        method: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        body = json.dumps(payload or {})
        return self._run_json(
            ["block", "call", "-s", session_id, "-b", block_id, method, body]
        )

    def api_call(
        self,
        method: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        args = ["api", "call"]
        if session_id:
            args.extend(["-s", session_id])
        args.extend([method, json.dumps(payload or {})])
        return self._run_json(args)

    def list_clients(self) -> List[Dict[str, Any]]:
        data = self._run_json(["client", "ls", "--json"])
        return list(data.get("clients") or [])

    def new_session(self, label: str, cwd: Optional[str] = None) -> Dict[str, Any]:
        args = ["new", label, "--json"]
        if cwd:
            args.extend(["-c", cwd])
        return self._run_json(args)

    def new_window(
        self,
        session_id: str,
        label: str,
        *,
        cwd: Optional[str] = None,
        focus: bool = True,
    ) -> Dict[str, Any]:
        args = ["window", "new", "-s", session_id]
        if label:
            args.append(label)
        if cwd:
            args.extend(["-c", cwd])
        args.append(f"--focus={'true' if focus else 'false'}")
        args.append("--json")
        return self._run_json(args)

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
        clamped = max(10, min(90, int(ratio_pct)))
        args = [
            "split",
            "-s",
            session_id,
            "-b",
            anchor_block_id,
            f"--split={direction}",
            f"--ratio={clamped}",
            f"--focus={'true' if focus else 'false'}",
            "--json",
        ]
        if cwd:
            args.extend(["-c", cwd])
        if label:
            args.extend(["--label", label])
        return self._run_json(args)

    def set_block_label(self, session_id: str, block_id: str, label: str) -> None:
        if not label:
            return
        self.api_call(
            "session.set_block_label",
            {"block_id": block_id, "label": label},
            session_id=session_id,
        )

    def focus_window(self, session_id: str, window_id: str) -> None:
        self._run(["window", "focus", "-s", session_id, window_id], check=True)

    def focus_block(self, session_id: str, block_id: str) -> None:
        self._run(["block", "focus", "-s", session_id, block_id], check=True)

    def select_session_in_app(self, session_id: str) -> bool:
        """Best-effort switch of the Rex desktop app to the target session."""
        try:
            clients = self.list_clients()
        except RexError:
            return False
        for client in clients:
            info = client.get("info") or {}
            if info.get("kind") == "app" and info.get("platform") == "macos":
                cid = client.get("client_id")
                if not cid:
                    continue
                proc = self._run(
                    ["-C", cid, "do", "session.select", f"session_id={session_id}"],
                    check=False,
                )
                if proc.returncode == 0:
                    return True
        return False

    def send_command(self, session_id: str, block_id: str, command: str) -> None:
        self._run(["send", "-s", session_id, "-b", block_id, command], check=True)
        self._run(["send-key", "-s", session_id, "-b", block_id, "enter"], check=True)

    def close_window(self, session_id: str, window_id: str) -> None:
        self._run(["window", "close", "-s", session_id, window_id], check=True)
