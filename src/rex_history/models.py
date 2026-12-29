from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class AgentInfo:
    kind: str  # "claude", "agy", "codex", "pi", etc.
    session_id: Optional[str] = None
    resume_cmd: Optional[str] = None
    topic: Optional[str] = None
    source: Optional[str] = None  # "resume_records", "lsof", "ps_args"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["AgentInfo"]:
        if not data:
            return None
        return cls(
            kind=data.get("kind", ""),
            session_id=data.get("session_id"),
            resume_cmd=data.get("resume_cmd"),
            topic=data.get("topic"),
            source=data.get("source"),
        )


@dataclass
class PaneSnapshot:
    block_id: str
    window_id: str
    session_id: str
    session_label: str
    window_label: str
    label: str
    cwd: Optional[str] = None
    title: Optional[str] = None
    fg_process: Optional[str] = None
    agent: Optional[AgentInfo] = None
    layer_kind: str = "tiled"  # "tiled" or "floating"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["agent"] = self.agent.to_dict() if self.agent else None
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PaneSnapshot":
        return cls(
            block_id=data["block_id"],
            window_id=data["window_id"],
            session_id=data["session_id"],
            session_label=data.get("session_label", ""),
            window_label=data.get("window_label", ""),
            label=data.get("label", "shell"),
            cwd=data.get("cwd"),
            title=data.get("title"),
            fg_process=data.get("fg_process"),
            agent=AgentInfo.from_dict(data.get("agent")),
            layer_kind=data.get("layer_kind", "tiled"),
        )


@dataclass
class TabSnapshot:
    window_id: str
    session_id: str
    session_label: str
    label: str
    focused_block_id: Optional[str] = None
    tiled_layout: Optional[Dict[str, Any]] = None
    panes: List[PaneSnapshot] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_id": self.window_id,
            "session_id": self.session_id,
            "session_label": self.session_label,
            "label": self.label,
            "focused_block_id": self.focused_block_id,
            "tiled_layout": self.tiled_layout,
            "panes": [p.to_dict() for p in self.panes],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TabSnapshot":
        return cls(
            window_id=data["window_id"],
            session_id=data["session_id"],
            session_label=data.get("session_label", ""),
            label=data.get("label", ""),
            focused_block_id=data.get("focused_block_id"),
            tiled_layout=data.get("tiled_layout"),
            panes=[PaneSnapshot.from_dict(p) for p in data.get("panes", [])],
        )


@dataclass
class SessionSnapshot:
    session_id: str
    label: str
    active_window_id: Optional[str] = None
    tabs: List[TabSnapshot] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "label": self.label,
            "active_window_id": self.active_window_id,
            "tabs": [t.to_dict() for t in self.tabs],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SessionSnapshot":
        return cls(
            session_id=data["session_id"],
            label=data.get("label", ""),
            active_window_id=data.get("active_window_id"),
            tabs=[TabSnapshot.from_dict(t) for t in data.get("tabs", [])],
        )


@dataclass
class ServerSnapshot:
    captured_at: str
    sessions: List[SessionSnapshot] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "captured_at": self.captured_at,
            "sessions": [s.to_dict() for s in self.sessions],
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ServerSnapshot":
        return cls(
            captured_at=data.get("captured_at", ""),
            sessions=[SessionSnapshot.from_dict(s) for s in data.get("sessions", [])],
        )
