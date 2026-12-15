"""CLI entrypoint for claude-archive."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from . import __version__
from .cdp import RETRYABLE, PageSession, fetch_live, open_accounts, websockets
from .media import download_media, fetch_server_chats
from .render import Chat, build_all, build_chat, find_conversation
from .store import Archive, ArchiveLock, log_line
from .util import (
    DB_NAME,
    DEFAULT_PORT,
    STORE_NAME,
    SourceError,
    default_archive_dir,
    log,
    read_text,
    short_date,
    short_id,
)


def load_file(path: Path) -> list[tuple[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise SourceError(f"cannot read {path}: {err}") from err
    if isinstance(data, dict) and isinstance(data.get("conversations"), list):
        data = data["conversations"]
    if isinstance(data, list):
        return [(str(i), item) for i, item in enumerate(data)]
    if isinstance(data, dict):
        if find_conversation(data) is not None:
            return [(str(data.get("uuid") or path.stem), data)]
        return [(str(k), v) for k, v in data.items()]
    raise SourceError(f"{path}: unrecognised JSON layout")


def load_raw(root: Path) -> list[tuple[str, Any]]:
    records = []
    for path in sorted((root / "raw").glob("*.json")):
        try:
            records.append((path.stem, json.loads(path.read_text(encoding="utf-8"))))
        except (OSError, ValueError) as err:
            log(f"  skipping {path.name}: {err}")
    return records


def load_records(args: argparse.Namespace) -> tuple[list[tuple[str, Any]], list[str], str]:
    if args.cmd == "rebuild":
        records = load_raw(args.archive)
        if not records:
            raise SourceError(f"nothing to rebuild: {args.archive / 'raw'} is missing or empty")
        return records, [], f"raw snapshots in {args.archive / 'raw'}"
    if args.from_file:
        path = Path(args.from_file).expanduser()
        return load_file(path), [], f"file {path}"
    return asyncio.run(fetch_live(args.host, args.port, args.db, args.store, args.batch))


def cmd_list(archive: Archive, chats: list[Chat], unparsed: list, source: str, as_json: bool) -> int:
    rows = sorted(((c, archive.status(c)) for c in chats), key=lambda pair: pair[0].updated, reverse=True)
    if as_json:
        print(
            json.dumps(
                [
                    {
                        "uuid": c.uuid, "title": c.title, "created_at": c.created,
                        "updated_at": c.updated, "messages": c.count, "status": s, "md": c.md_rel,
                    }
                    for c, s in rows
                ],
                ensure_ascii=False,
                indent=1,
            )
        )
        return 0
    print(f"{'UPDATED':10}  {'MSGS':>5}  {'STATUS':8}  {'ID':8}  TITLE")
    for c, s in rows:
        print(f"{short_date(c.updated):10}  {c.count:>5}  {s:8}  {short_id(c.uuid):8}  {c.title[:80]}")
    tally = Counter(s for _, s in rows)
    print(f"\n{len(rows)} chats from {source}: {tally['new']} new, {tally['changed']} changed, {tally['archived']} archived; {len(unparsed)} unparsed")
    return 0


def cmd_show(root: Path, args: argparse.Namespace) -> int:
    matches = sorted(p for p in (root / "raw").glob("*.json") if p.stem.startswith(args.id))
    if not matches:
        log(f"no archived chat has an ID starting with {args.id!r}")
        return 2
    if len(matches) > 1:
        log("ambiguous prefix:\n  " + "\n  ".join(p.stem for p in matches))
        return 2
    try:
        record = json.loads(matches[0].read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        log(f"cannot read {matches[0]}: {err}")
        return 2
    chat = build_chat(matches[0].stem, record, args.all_branches)
    if chat is None:
        log("record has no chat messages")
        return 1
    sys.stdout.write(chat.markdown)
    return 0


def cmd_search(root: Path, args: argparse.Namespace) -> int:
    try:
        pattern = re.compile(args.pattern, re.IGNORECASE)
    except re.error as err:
        log(f"bad pattern: {err}")
        return 2
    chats_dir = root / "chats"
    if not chats_dir.is_dir():
        log(f"no archive at {root}")
        return 1
    hits = 0
    for path in sorted(chats_dir.glob("*.md")):
        for lineno, line in enumerate((read_text(path) or "").splitlines(), 1):
            if not pattern.search(line):
                continue
            snippet = line.strip()
            print(f"{path.name}:{lineno}: {snippet[:200]}{'...' if len(snippet) > 200 else ''}")
            hits += 1
            if hits >= args.limit:
                return 0
    if hits == 0:
        log("no matches")
        return 1
    return 0


async def sync_account(page: dict, org: str, base: Path, args: argparse.Namespace) -> int:
    root = base / f"org-{org[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    only: list[str] = args.only
    source = f"claude.ai org {org[:8]}"
    with ArchiveLock(root):
        archive = Archive(root)
        cached: list[tuple[str, Any]] = []
        fetched: list[tuple[str, Any]] = []
        failures: list[str] = []
        try:
            cached, cache_failures, _ = await fetch_live(args.host, args.port, args.db, args.store, args.batch, pages=[page])
            failures += cache_failures
        except RETRYABLE as err:
            failures.append(f"browser cache: {err}")
        remote_n = 0
        try:
            fetched, server_failures, remote_n = await fetch_server_chats(page, org, archive.index["chats"], only, root)
            failures += server_failures
        except RETRYABLE as err:
            failures.append(f"server: {err}")

        server_uuids = {uuid for uuid, _ in fetched}
        cache_chats, unparsed = build_all(cached, args.all_branches)
        chats = [
            c for c in cache_chats
            if c.uuid not in server_uuids and archive.index["chats"].get(c.uuid, {}).get("updated_at") != c.updated
        ]
        server_chats, server_unparsed = build_all(fetched, args.all_branches)
        chats += server_chats
        unparsed += server_unparsed

        if chats or unparsed:
            counts = archive.sync(chats, unparsed, only)
            rc = report_sync(source, counts, archive, failures, unparsed, only, archive.orphans(), root)
        else:
            rc = 1 if failures else 0
        print(f"    chats: {len(archive.index['chats'])} archived ({remote_n} listed)", flush=True)

        session = PageSession(page["webSocketDebuggerUrl"])
        try:
            await session.open()
            try:
                todo, ok, bad = await download_media(session, org, root, archive.index["chats"], only, args.retry_missing)
            finally:
                await session.close()
        except RETRYABLE as err:
            print(f"    files not downloaded: {err}", flush=True)
            media_rc = 2
        else:
            print(f"    files: saved {ok}, unavailable {bad} of {todo}", flush=True)
            media_rc = 1 if bad else 0
    return max(rc, media_rc)


async def sync_all(args: argparse.Namespace) -> int:
    if websockets is None:
        raise SourceError("live browser mode needs websockets: pip install websockets")
    accounts = await open_accounts(args.host, args.port)
    if not accounts:
        raise SourceError(f"no signed-in claude.ai tab found on port {args.port}")
    worst = 0
    for org, page in accounts.items():
        try:
            rc = await sync_account(page, org, args.archive, args)
        except (SystemExit, RETRYABLE) as err:
            print(f"    error: {err}", flush=True)
            rc = 2
        worst = max(worst, rc)
    return worst


def report_sync(
    source: str, counts: Counter, archive: Archive, failures: list[str],
    unparsed: list, only: list[str], orphans: list[str], root: Path,
) -> int:
    handled = counts["new"] + counts["updated"] + counts["unchanged"]
    print(f"Source:  {source}")
    print(f"Chats:   {handled} processed, {counts['new']} new, {counts['updated']} updated, {counts['unchanged']} unchanged")
    for state, chat in archive.changes[:25]:
        print(f"  {state:8} {short_date(chat.updated)}  {chat.title[:70]}")
    if unparsed and not only:
        print(f"Unrecognised records (kept in raw/_unparsed/): {len(unparsed)}")
    if failures:
        print(f"Could not read {len(failures)} record(s):")
        for item in failures[:10]:
            print(f"  - {item}")
    if orphans:
        print("Orphaned files in chats/: " + ", ".join(orphans[:5]))
    print(f"Archive: {root}")
    for state, chat in archive.changes:
        log_line(root, f"{state} {chat.uuid} {chat.md_rel}")
    return 1 if failures or counts["errors"] else 0


def build_parser() -> argparse.ArgumentParser:
    default_dir = default_archive_dir()
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--archive", type=Path, default=None, help=f"Archive path (default: {default_dir})")
    common.add_argument("--from-file", metavar="FILE", help="Import chats from JSON export instead of browser")
    common.add_argument("--host", default="127.0.0.1", help="Browser debugging host (default: 127.0.0.1)")
    common.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Browser debugging port (default: {DEFAULT_PORT})")
    common.add_argument("--db", default=DB_NAME, help=f"IndexedDB database name (default: {DB_NAME})")
    common.add_argument("--store", default=STORE_NAME, help=f"Object store name (default: {STORE_NAME})")
    common.add_argument("--batch", type=int, default=25, help="Records per CDP batch")
    common.add_argument("--all-branches", action="store_true", help="Include edited/regenerated branches")

    parser = argparse.ArgumentParser(prog="claude-archive", description="Archive claude.ai chats and files locally")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p_list = commands.add_parser("list", parents=[common], help="List chats and archive status")
    p_list.add_argument("--json", dest="as_json", action="store_true", help="JSON output")

    p_sync = commands.add_parser("sync", parents=[common], help="Archive open claude.ai accounts (default)")
    p_sync.add_argument("--only", nargs="+", metavar="ID", default=[], help="Filter by UUID prefix")
    p_sync.add_argument("--retry-missing", action="store_true", help="Retry previously unavailable files")

    p_show = commands.add_parser("show", parents=[common], help="Print one archived chat as Markdown")
    p_show.add_argument("id", help="UUID prefix")

    p_search = commands.add_parser("search", parents=[common], help="Regex search across archived chats")
    p_search.add_argument("pattern", help="Regular expression")
    p_search.add_argument("--limit", type=int, default=100, help="Max matches")

    commands.add_parser("rebuild", parents=[common], help="Re-render Markdown from raw/ snapshots")
    return parser


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    args_list = sys.argv[1:] if argv is None else argv
    if not args_list:
        args_list = ["sync"]
    parser = build_parser()
    args = parser.parse_args(args_list)
    if args.cmd == "sync" and args.from_file and args.archive is None:
        parser.error("sync --from-file needs --archive FOLDER")
    args.archive = Path(args.archive or default_archive_dir()).expanduser()
    for name, default in (("as_json", False), ("only", []), ("retry_missing", False)):
        if not hasattr(args, name):
            setattr(args, name, default)
    return args


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    args = parse_args(argv)
    root: Path = args.archive

    if args.cmd == "show":
        return cmd_show(root, args)
    if args.cmd == "search":
        return cmd_search(root, args)
    if args.cmd == "sync" and not args.from_file:
        try:
            return asyncio.run(sync_all(args))
        except SourceError as err:
            log(f"error: {err}")
            return 2

    try:
        records, failures, source = load_records(args)
    except SourceError as err:
        log(f"error: {err}")
        return 2

    chats, unparsed = build_all(records, args.all_branches)
    if args.cmd == "list":
        return cmd_list(Archive(root), chats, unparsed, source, args.as_json)
    if not records:
        log(f"nothing to archive from {source}")
        return 1 if failures else 0

    root.mkdir(parents=True, exist_ok=True)
    with ArchiveLock(root):
        archive = Archive(root)
        counts = archive.sync(chats, unparsed, args.only)
        orphans = archive.orphans()
    return report_sync(source, counts, archive, failures, unparsed, args.only, orphans, root)
