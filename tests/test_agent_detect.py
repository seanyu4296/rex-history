from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from rex_history.agent_detect import detect_agent, extract_topic


class TestAgentDetect(unittest.TestCase):
    def test_claude_from_resume_records(self) -> None:
        records = {
            "records": [
                {
                    "program": "claude",
                    "chosen": True,
                    "command": ["claude", "--resume", "aaaaaaaa-1111-4111-8111-111111111111"],
                }
            ]
        }
        info = detect_agent({"foreground": {"name": "2.1.358", "argv0": "claude"}}, records, probe_system=False)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.kind, "claude")
        self.assertEqual(info.session_id, "aaaaaaaa-1111-4111-8111-111111111111")
        self.assertEqual(info.resume_cmd, "claude --resume aaaaaaaa-1111-4111-8111-111111111111")
        self.assertEqual(info.source, "resume_records")

    def test_codex_normalizes_homebrew_binary_path(self) -> None:
        records = {
            "records": [
                {
                    "program": "codex",
                    "chosen": True,
                    "command": [
                        "/opt/homebrew/Caskroom/codex/0.180.0/bin/codex",
                        "resume",
                        "bbbbbbbb-2222-7222-8222-222222222222",
                    ],
                }
            ]
        }
        info = detect_agent({"foreground": {"name": "codex", "argv0": "codex"}}, records, probe_system=False)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.kind, "codex")
        self.assertEqual(info.session_id, "bbbbbbbb-2222-7222-8222-222222222222")
        self.assertEqual(info.resume_cmd, "codex resume bbbbbbbb-2222-7222-8222-222222222222")

    def test_antigravity_from_ps_args(self) -> None:
        proc = {"foreground": {"pid": 123, "name": "antigravity", "argv0": "/opt/homebrew/.../antigravity"}}
        info = detect_agent(
            proc,
            {"records": []},
            ps_args="/opt/homebrew/.../antigravity --conversation=cccccccc-3333-4333-8333-333333333333",
            lsof_paths=[],
            probe_system=False,
        )
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.kind, "agy")
        self.assertEqual(info.session_id, "cccccccc-3333-4333-8333-333333333333")
        self.assertEqual(info.resume_cmd, "agy --conversation=cccccccc-3333-4333-8333-333333333333")
        self.assertEqual(info.source, "ps_args")

    def test_antigravity_fresh_session_from_lsof(self) -> None:
        proc = {"foreground": {"pid": 456, "name": "antigravity", "argv0": "/opt/homebrew/.../antigravity"}}
        lsof_paths = [
            "/Users/alice/.gemini/antigravity-cli/brain",
            "/Users/alice/.gemini/antigravity-cli/brain/dddddddd-4444-4444-8444-444444444444",
        ]
        info = detect_agent(
            proc,
            {"records": []},
            ps_args="/opt/homebrew/.../antigravity",
            lsof_paths=lsof_paths,
            probe_system=False,
        )
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.kind, "agy")
        self.assertEqual(info.session_id, "dddddddd-4444-4444-8444-444444444444")
        self.assertEqual(info.resume_cmd, "agy --conversation=dddddddd-4444-4444-8444-444444444444")
        self.assertEqual(info.source, "lsof")

    def test_plain_shell_returns_none(self) -> None:
        proc = {"foreground": {"pid": 789, "name": "zsh", "argv0": "-zsh"}}
        info = detect_agent(proc, {"records": []}, probe_system=False)
        self.assertIsNone(info)

    def test_extract_topic_agy_and_claude_and_codex(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)

            agy_id = "eeeeeeee-5555-4555-8555-555555555555"
            agy_path = home / ".gemini/antigravity-cli/brain" / agy_id / ".system_generated/logs/transcript.jsonl"
            agy_path.parent.mkdir(parents=True)
            agy_path.write_text(
                json.dumps(
                    {
                        "type": "USER_INPUT",
                        "source": "USER_EXPLICIT",
                        "content": "<USER_REQUEST>\nsimplify ui for reader\n</USER_REQUEST>",
                    }
                )
                + "\n"
            )
            self.assertEqual(extract_topic("agy", agy_id, home_dir=home), "simplify ui for reader")

            claude_id = "ffffffff-6666-4666-8666-666666666666"
            claude_path = home / ".claude/projects/-Users-alice-infra" / f"{claude_id}.jsonl"
            claude_path.parent.mkdir(parents=True)
            claude_path.write_text(
                json.dumps({"type": "ai-title", "aiTitle": "Offsite backup cost analysis"}) + "\n"
            )
            self.assertEqual(
                extract_topic("claude", claude_id, cwd="/Users/alice/infra", home_dir=home),
                "Offsite backup cost analysis",
            )

            codex_id = "12121212-7777-7777-8777-777777777777"
            codex_path = home / ".codex/sessions/2026/12/28" / f"rollout-{codex_id}.jsonl"
            codex_path.parent.mkdir(parents=True)
            codex_path.write_text(
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "scope out the syncing design"}],
                        },
                    }
                )
                + "\n"
            )
            self.assertEqual(extract_topic("codex", codex_id, home_dir=home), "scope out the syncing design")

    def test_claude_tail_seek_finds_title_in_large_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cid = "11111111-2222-3333-4444-555555555555"
            path = home / ".claude/projects/-Users-alice-big" / f"{cid}.jsonl"
            path.parent.mkdir(parents=True)
            with path.open("w") as fh:
                filler = json.dumps({"type": "progress", "blob": "x" * 1000}) + "\n"
                for _ in range(260):
                    fh.write(filler)
                fh.write(json.dumps({"type": "ai-title", "aiTitle": "Tail title found"}) + "\n")
            self.assertEqual(
                extract_topic("claude", cid, cwd="/Users/alice/big", home_dir=home),
                "Tail title found",
            )


if __name__ == "__main__":
    unittest.main()
