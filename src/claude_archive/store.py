"""On-disk archive index, deduplication, and single-writer file lock."""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any

from .render import Chat
from .util import (
    SCHEMA,
    atomic_write,
    json_text,
    log,
    now_iso,
    pid_alive,
    read_text,
    safe_name,
    sha256,
    short_date,
    write_if_changed,
)


class Archive:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.index_path = root / "index.json"
        self.index = self._load_index()
        self.changes: list[tuple[str, Chat]] = []

    def _load_index(self) -> dict:
        text = read_text(self.index_path)
        if text is None:
            return {"schema": SCHEMA, "chats": {}}
        try:
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("chats"), dict):
                return data
            raise ValueError("unexpected structure")
        except ValueError as err:
            moved = self.index_path.with_name(f"index.json.broken-{int(time.time())}")
            self.index_path.replace(moved)
            log(f"warning: unreadable index.json ({err}); moved to {moved.name}")
            return {"schema": SCHEMA, "chats": {}}

    def status(self, chat: Chat) -> str:
        prev = self.index["chats"].get(chat.uuid)
        if prev is None:
            return "new"
        same = (
            prev.get("md") == chat.md_rel
            and prev.get("md_sha256") == sha256(chat.markdown)
            and prev.get("raw_sha256") == sha256(chat.raw_text)
            and (self.root / chat.md_rel).is_file()
            and (self.root / chat.raw_rel).is_file()
        )
        return "archived" if same else "changed"

    def write_chat(self, chat: Chat) -> str:
        prev = self.index["chats"].get(chat.uuid)
        wrote = write_if_changed(self.root / chat.raw_rel, chat.raw_text)
        wrote = write_if_changed(self.root / chat.md_rel, chat.markdown) or wrote
        if prev and prev.get("md") not in (None, chat.md_rel):
            old = self.root / prev["md"]
            if old.is_file():
                old.unlink()
                wrote = True
        entry = {
            "title": chat.title,
            "created_at": chat.created,
            "updated_at": chat.updated,
            "model": chat.model,
            "messages": chat.count,
            "branch": chat.branch,
            "md": chat.md_rel,
            "raw": chat.raw_rel,
            "md_sha256": sha256(chat.markdown),
            "raw_sha256": sha256(chat.raw_text),
        }
        if prev != entry:
            self.index["chats"][chat.uuid] = entry
            wrote = True
        if prev is None:
            return "new"
        return "updated" if wrote else "unchanged"

    def sync(self, chats: list[Chat], unparsed: list[tuple[str, Any]], only: list[str]) -> Counter:
        counts: Counter = Counter()
        self.changes = []
        for chat in chats:
            if only and not any(chat.uuid.startswith(p) or chat.key.startswith(p) for p in only):
                continue
            try:
                state = self.write_chat(chat)
                (self.root / "raw" / "_unparsed" / f"{safe_name(chat.uuid)}.json").unlink(missing_ok=True)
                (self.root / "raw" / "_unparsed" / f"{safe_name(chat.key)}.json").unlink(missing_ok=True)
            except OSError as err:
                counts["errors"] += 1
                log(f"  write failed for {chat.uuid}: {err}")
                continue
            counts[state] += 1
            if state != "unchanged":
                self.changes.append((state, chat))
        if not only:
            for key, record in unparsed:
                try:
                    write_if_changed(self.root / "raw" / "_unparsed" / f"{safe_name(key)}.json", json_text(record))
                except OSError as err:
                    counts["errors"] += 1
                    log(f"  write failed for unparsed record {key}: {err}")
        atomic_write(self.index_path, json_text(self.index, sort_keys=True))
        write_if_changed(self.root / "INDEX.md", self.index_markdown())
        return counts

    def index_markdown(self) -> str:
        rows = sorted(self.index["chats"].items(), key=lambda kv: str(kv[1].get("updated_at") or ""), reverse=True)
        lines = [
            "# Claude chat archive",
            "",
            f"{len(rows)} chats, newest first. Files in `chats/` are generated.",
            "",
            "| Updated | Created | Msgs | Title | File |",
            "|---|---|---:|---|---|",
        ]
        for _uuid, entry in rows:
            title = str(entry.get("title") or "").replace("|", "\\|")
            md = str(entry.get("md") or "")
            lines.append(
                f"| {short_date(entry.get('updated_at'))} | {short_date(entry.get('created_at'))} "
                f"| {entry.get('messages', '')} | {title} | [{Path(md).name}]({md}) |"
            )
        return "\n".join(lines) + "\n"

    def orphans(self) -> list[str]:
        known = {entry.get("md") for entry in self.index["chats"].values()}
        found = (p.relative_to(self.root).as_posix() for p in (self.root / "chats").glob("*.md"))
        return sorted(rel for rel in found if rel not in known)


class ArchiveLock:
    def __init__(self, root: Path) -> None:
        self.path = root / ".sync.lock"

    def __enter__(self):
        for _ in range(3):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                holder = (read_text(self.path) or "").strip()
                if holder.isdigit():
                    if pid_alive(int(holder)):
                        raise SystemExit(f"another sync is running (pid {holder}); delete {self.path} if stale")
                else:
                    try:
                        if time.time() - self.path.stat().st_mtime < 60:
                            raise SystemExit(f"another sync is starting ({self.path})")
                    except FileNotFoundError:
                        continue
                self.path.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w") as fh:
                fh.write(str(os.getpid()))
            return self
        raise SystemExit(f"could not acquire lock {self.path}")

    def __exit__(self, *exc: object) -> bool:
        self.path.unlink(missing_ok=True)
        return False


def log_line(root: Path, message: str) -> None:
    with open(root / "sync.log", "a", encoding="utf-8") as fh:
        fh.write(f"{now_iso()}  {message}\n")
