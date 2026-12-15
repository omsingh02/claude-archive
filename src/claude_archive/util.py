"""Shared constants and filesystem helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any

DEFAULT_PORT = 9223
DB_NAME = "claude-conversation-store"
STORE_NAME = "trees"
MAX_TOOL_OUTPUT = 20_000
SENDER_NAMES = {"human": "You", "user": "You", "assistant": "Claude"}
SCHEMA = 1
BATCH_ATTEMPTS = 3
REQUEST_TRIES = 5
SERVER_DELAY = 0.4
MEDIA_DELAY = 0.25
MEDIA_MAX_BYTES = 32 * 1024 * 1024
MEDIA_MIN_AVAILABLE_KB = 3 * 1024 * 1024
MEDIA_EXT = {"image/webp": ".webp", "image/png": ".png", "image/jpeg": ".jpg", "application/pdf": ".pdf"}


class SourceError(RuntimeError):
    """Browser, network, or input file error."""


def default_archive_dir() -> Path:
    if env := os.environ.get("CLAUDE_ARCHIVE_DIR"):
        return Path(env).expanduser()
    xdg = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return xdg / "claude-archive"


def log(message: str) -> None:
    print(message, file=sys.stderr)


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def json_text(obj: Any, sort_keys: bool = False) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=sort_keys) + "\n"


def as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def write_if_changed(path: Path, text: str) -> bool:
    if read_text(path) == text:
        return False
    atomic_write(path, text)
    return True


def slugify(text: str, maxlen: int = 60) -> str:
    norm = unicodedata.normalize("NFKC", text)
    norm = re.sub(r"\W+", "-", norm).strip("-_").lower()
    return norm[:maxlen].strip("-") or "untitled"


def safe_name(text: Any) -> str:
    return re.sub(r"[^0-9A-Za-z._-]", "_", str(text))[:120] or "unnamed"


def short_id(uuid: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", uuid)[:8] or "noid"


def short_date(ts: Any) -> str:
    match = re.match(r"\d{4}-\d{2}-\d{2}", str(ts or ""))
    return match.group(0) if match else "unknown"


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def available_kb() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return MEDIA_MIN_AVAILABLE_KB
