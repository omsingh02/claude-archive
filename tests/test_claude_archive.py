from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from claude_archive import cli, media, render, store


class ClaudeArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="claude-archive-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_branch_selection_and_safe_fence(self) -> None:
        conv = {
            "uuid": "11111111-2222-3333-4444-555555555555",
            "name": "Test chat",
            "created_at": "2026-01-02T00:00:00Z",
            "updated_at": "2026-01-03T00:00:00Z",
            "current_leaf_message_uuid": "m3",
            "chat_messages": [
                {"uuid": "m1", "sender": "human", "text": "hi"},
                {"uuid": "m2_old", "parent_message_uuid": "m1", "sender": "assistant", "text": "stale branch"},
                {
                    "uuid": "m3",
                    "parent_message_uuid": "m1",
                    "sender": "assistant",
                    "content": [{"type": "text", "text": "```\nnested\n```"}],
                },
            ],
        }
        msgs, note = render.select_messages(conv, all_branches=False)
        self.assertEqual([m["uuid"] for m in msgs], ["m1", "m3"])
        self.assertIn("active branch", note)
        chat = render.build_chat("k1", conv, all_branches=False)
        self.assertIsNotNone(chat)
        self.assertNotIn("stale branch", chat.markdown)
        self.assertIn("````", render.fence("```\ncode\n```", "md")[0])

    def test_from_file_sync_show_search_rebuild_and_rename(self) -> None:
        export = self.tmp / "export.json"
        arch = self.tmp / "arch"
        conv = {
            "uuid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "name": "First Title",
            "created_at": "2026-02-01T10:00:00Z",
            "updated_at": "2026-02-01T10:05:00Z",
            "chat_messages": [
                {"uuid": "u1", "sender": "human", "text": "find needle"},
                {"uuid": "u2", "parent_message_uuid": "u1", "sender": "assistant", "text": "found it"},
            ],
        }
        export.write_text(json.dumps([conv]), encoding="utf-8")
        self.assertEqual(cli.main(["sync", "--from-file", str(export), "--archive", str(arch)]), 0)
        self.assertTrue((arch / "INDEX.md").is_file())
        first_md = list((arch / "chats").glob("*.md"))
        self.assertEqual(len(first_md), 1)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["show", "--archive", str(arch), "aaaaaaaa"]), 0)
        self.assertIn("find needle", buf.getvalue())

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(cli.main(["search", "--archive", str(arch), "needle"]), 0)
        self.assertIn("find needle", buf.getvalue())

        # Title change replaces old markdown filename cleanly
        conv["name"] = "Renamed Title"
        conv["updated_at"] = "2026-02-01T10:06:00Z"
        export.write_text(json.dumps([conv]), encoding="utf-8")
        self.assertEqual(cli.main(["sync", "--from-file", str(export), "--archive", str(arch)]), 0)
        self.assertEqual(len(list((arch / "chats").glob("*.md"))), 1)
        self.assertFalse(first_md[0].exists())
        self.assertEqual(cli.main(["rebuild", "--archive", str(arch)]), 0)

    def test_lock_stale_recovery_and_path_containment(self) -> None:
        arch = self.tmp / "locktest"
        arch.mkdir()
        (arch / ".sync.lock").write_text("99999999", encoding="utf-8")
        with store.ArchiveLock(arch):
            self.assertTrue((arch / ".sync.lock").is_file())
        self.assertFalse((arch / ".sync.lock").exists())

        with self.assertRaises(ValueError):
            media.safe_target(arch, "../../escape")
        self.assertEqual(media.rel_path("/mnt/user-data/outputs/../../etc/passwd", "/mnt/user-data/outputs/"), "etc/passwd")

    def test_code_session_render_and_file_extraction(self) -> None:
        conv = {
            "uuid": "cccccccc-1111-2222-3333-444444444444",
            "name": "Code session test",
            "created_at": "2026-12-18T03:20:00Z",
            "updated_at": "2026-12-18T03:31:57Z",
            "chat_messages": [
                {"uuid": "m0", "sender": "assistant", "content": [{"type": "tool_use", "name": "prepare_session", "input": {}}]},
                {"uuid": "m1", "parent_message_uuid": "m0", "sender": "human", "text": "go"},
            ],
            "code_session": {
                "session": {"id": "cse_1", "worker_status": "idle"},
                "events": [
                    {"sequence_num": "2", "created_at": "2026-12-18T03:20:03Z", "payload": {"type": "user", "message": {"content": [{"type": "text", "text": "<system-reminder>tz</system-reminder>"}, {"type": "text", "text": "go"}]}}},
                    {"sequence_num": "5", "created_at": "2026-12-18T03:20:10Z", "payload": {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Write", "input": {"file_path": "/home/claude/work/shims/minreq/src/lib.rs", "content": "pub fn get() {}\n"}}]}}},
                    {"sequence_num": "6", "created_at": "2026-12-18T03:20:11Z", "payload": {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}},
                    {"sequence_num": "7", "created_at": "2026-12-18T03:20:12Z", "payload": {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/home/claude/work/shims/minreq/src/lib.rs", "old_string": "get()", "new_string": "get() -> i32"}}]}}},
                    {"sequence_num": "9", "created_at": "2026-12-18T03:20:15Z", "payload": {"type": "result", "is_error": True, "result": "rate limit"}},
                ],
            },
        }
        self.assertTrue(media.has_prepare_session(conv))
        chat = render.build_chat("k", conv, all_branches=False)
        self.assertIsNotNone(chat)
        self.assertIn("code session", chat.branch)
        self.assertNotIn("<system-reminder>", chat.markdown)
        self.assertIn("```rs\npub fn get() {}\n```", chat.markdown)
        self.assertIn("session error: rate limit", chat.markdown)

        plan = media.plan_chat(conv)
        self.assertEqual(plan["files"], [("files/home/claude/work/shims/minreq/src/lib.rs", "pub fn get() -> i32 {}\n")])

        arch = self.tmp / "cs"
        (arch / "raw").mkdir(parents=True)
        (arch / "raw/legacy.json").write_text(json.dumps({"chat_messages": [{"content": [{"type": "tool_use", "name": "prepare_session"}]}]}), encoding="utf-8")
        self.assertFalse(media.has_server_copy(arch, {"raw": "raw/legacy.json"}))
        (arch / "raw/full.json").write_text(json.dumps(conv), encoding="utf-8")
        self.assertTrue(media.has_server_copy(arch, {"raw": "raw/full.json"}))
