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
