"""Server conversation fetching and artifact extraction/download."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote as url_quote

from .cdp import RETRYABLE, PageSession
from .render import find_conversation
from .util import (
    MEDIA_DELAY,
    MEDIA_EXT,
    MEDIA_MAX_BYTES,
    MEDIA_MIN_AVAILABLE_KB,
    REQUEST_TRIES,
    SERVER_DELAY,
    SourceError,
    atomic_write,
    available_kb,
    json_text,
    read_text,
    write_if_changed,
)

SERVER_LIST_JS = """(async () => {
  const r = await fetch(`/api/organizations/${__ORG__}/chat_conversations`, {credentials: 'same-origin'});
  return JSON.stringify({status: r.status, text: r.ok ? await r.text() : null});
})()"""
SERVER_GET_JS = """(async () => {
  const u = `/api/organizations/${__ORG__}/chat_conversations/${__UUID__}` +
            `?tree=True&rendering_mode=messages&render_all_tools=true`;
  const r = await fetch(u, {credentials: 'same-origin'});
  return JSON.stringify({status: r.status, retry: r.headers.get('retry-after'),
                         text: r.ok ? await r.text() : null});
})()"""
CODE_SESSIONS_JS = """(async () => {
  const u = `/v1/code/sessions?tags=${encodeURIComponent('bard-conversation:' + __UUID__)}`;
  const r = await fetch(u, {
    credentials: 'same-origin',
    headers: {'anthropic-version': '2023-06-01', 'x-organization-uuid': __ORG__},
  });
  return JSON.stringify({status: r.status, retry: r.headers.get('retry-after'),
                         text: r.ok ? await r.text() : null});
})()"""
CODE_EVENTS_JS = """(async () => {
  const after = __AFTER__ ? `&after_id=${encodeURIComponent(__AFTER__)}` : '';
  const u = `/v1/code/sessions/${__SID__}/events?limit=200${after}`;
  const r = await fetch(u, {
    credentials: 'same-origin',
    headers: {'anthropic-version': '2023-06-01', 'x-organization-uuid': __ORG__},
  });
  return JSON.stringify({status: r.status, retry: r.headers.get('retry-after'),
                         text: r.ok ? await r.text() : null});
})()"""
FILE_GET_JS = """(async () => {
  const r = await fetch(__URL__, {credentials: 'same-origin'});
  if (!r.ok) return JSON.stringify({status: r.status, retry: r.headers.get('retry-after')});
  const len = +r.headers.get('content-length') || 0;
  if (len > __MAX__) { await r.body.cancel(); return JSON.stringify({status: 200, skipped: len}); }
  const reader = r.body.getReader(), chunks = []; let total = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    total += value.length;
    if (total > __MAX__) { await reader.cancel(); return JSON.stringify({status: 200, skipped: total}); }
    chunks.push(value);
  }
  const url = await new Promise((resolve, reject) => {
    const fr = new FileReader(); fr.onload = () => resolve(fr.result); fr.onerror = () => reject(fr.error);
    fr.readAsDataURL(new Blob(chunks));
  });
  return JSON.stringify({status: 200, type: r.headers.get('content-type'), b64: url.slice(url.indexOf(',') + 1)});
})()"""


def clean(part: str) -> str:
    part = re.sub(r"[^0-9A-Za-z._ ()+-]", "_", part).strip(" .")
    return part[:120] or "unnamed"


def rel_path(path: str, root: str) -> str:
    p = path.removeprefix(root)
    parts = [clean(x) for x in p.split("/") if x not in ("", ".", "..")]
    return "/".join(parts) or "unnamed"


def safe_target(base_dir: Path, rel: str) -> Path:
    base = base_dir.resolve()
    target = (base / rel).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"unsafe relative path: {rel!r}")
    return target


def _apply_file_tool(files: dict[str, str], block: dict) -> None:
    name, inp = block.get("name"), block.get("input") or {}
    fp = inp.get("file_path")
    if not isinstance(fp, str) or not fp:
        return
    if name == "Write" and isinstance(inp.get("content"), str):
        files[fp] = inp["content"]
    elif name == "Edit" and fp in files:
        old, new = inp.get("old_string"), inp.get("new_string")
        if isinstance(old, str) and isinstance(new, str):
            files[fp] = files[fp].replace(old, new) if inp.get("replace_all") else files[fp].replace(old, new, 1)


def plan_chat(conv: dict) -> dict:
    jobs, widgets, attachments, links, files = {}, [], [], set(), {}
    for mi, m in enumerate(conv.get("chat_messages") or []):
        for f in (m.get("files") or []) + (m.get("files_v2") or []):
            u8, name, kind = str(f.get("file_uuid"))[:8], f.get("file_name") or "unnamed", f.get("file_kind")
            sub = f"uploads/{u8}_{clean(name)}"
            size = str(f.get("size_bytes") or 0)
            if size.isdigit() and int(size) > MEDIA_MAX_BYTES:
                jobs[sub] = ("none", f"not downloaded: {size} bytes > {MEDIA_MAX_BYTES} byte cap")
            elif f.get("path"):
                jobs[sub] = ("wiggle", f["path"])
            elif kind == "image":
                jobs[sub] = ("files", f"{f['file_uuid']}/preview")
            elif kind == "document":
                jobs[sub] = ("files", f"{f['file_uuid']}/document_pdf")
            else:
                jobs[sub] = ("none", "no download path recorded")
        for a in m.get("attachments") or []:
            if isinstance(a.get("extracted_content"), str):
                attachments.append(
                    (f"attachments/{str(a.get('id'))[:8]}_{clean(a.get('file_name') or 'attachment')}", a["extracted_content"])
                )
        for b in m.get("content") or []:
            if b.get("type") == "tool_use":
                inp, name = b.get("input") or {}, b.get("name")
                if name == "present_files":
                    for fp in inp.get("filepaths") or []:
                        jobs.setdefault(f"outputs/{rel_path(fp, '/mnt/user-data/outputs/')}", ("wiggle", fp))
                elif name == "SendUserFile":
                    for fp in inp.get("files") or []:
                        jobs.setdefault(f"outputs/{rel_path(fp, '/mnt/user-data/outputs/')}", ("wiggle", fp))
                elif name in ("create_file", "str_replace") and str(inp.get("path", "")).startswith("/mnt/user-data/outputs/"):
                    jobs.setdefault(f"outputs/{rel_path(inp['path'], '/mnt/user-data/outputs/')}", ("wiggle", inp["path"]))
                elif name == "visualize:show_widget" and isinstance(inp.get("widget_code"), str):
                    widgets.append((f"widgets/{mi:03d}_{clean(inp.get('title') or 'widget')}.html", inp["widget_code"]))
                elif not isinstance(conv.get("code_session"), dict):
                    _apply_file_tool(files, b)
            text = json.dumps(b, ensure_ascii=False)
            links.update(re.findall(r"https://claude\.ai/(?:code/)?artifact/[A-Za-z0-9-]+", text))
    code_sess = conv.get("code_session")
    if isinstance(code_sess, dict):
        events = sorted(code_sess.get("events") or [], key=lambda e: int(e.get("sequence_num") or 0))
        for ev in events:
            payload = ev.get("payload") or {}
            msg = payload.get("message") if isinstance(payload.get("message"), dict) else {}
            for b in msg.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    _apply_file_tool(files, b)
                links.update(re.findall(r"https://claude\.ai/(?:code/)?artifact/[A-Za-z0-9-]+", json.dumps(b, ensure_ascii=False)))
    extracted_files = [(f"files/{rel_path(fp, '/')}", body) for fp, body in sorted(files.items())]
    return {"jobs": jobs, "widgets": widgets, "attachments": attachments, "files": extracted_files, "links": sorted(links)}


def has_prepare_session(conv: dict) -> bool:
    return any(
        isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "prepare_session"
        for m in (conv.get("chat_messages") or [])
        for b in (m.get("content") or [])
    )


def has_server_copy(root: Path, entry: dict) -> bool:
    text = read_text(root / str(entry.get("raw", "")))
    if text is None or '"chat_messages"' not in text:
        return False
    if '"prepare_session"' in text and '"code_session"' not in text:
        return False
    if '"code_session"' in text:
        try:
            sess = (json.loads(text).get("code_session") or {}).get("session") or {}
            if sess.get("worker_status") not in (None, "idle"):
                return False
        except ValueError:
            return False
    return True


async def _fetch_json(session: PageSession, js: str, label: str) -> tuple[Any, str | None]:
    for attempt in range(1, REQUEST_TRIES + 1):
        try:
            res = await session.call_json(js)
        except RETRYABLE as err:
            res = {"status": 0, "text": None, "retry": None}
            print(f"    {label}: {err}", flush=True)
            await session.reconnect()
        if res["status"] == 200:
            try:
                return json.loads(res["text"]), None
            except (TypeError, ValueError) as err:
                return None, f"invalid JSON ({err})"
        if res["status"] in (401, 403, 404):
            return None, f"HTTP {res['status']}"
        wait = float(res.get("retry") or 2**attempt)
        await asyncio.sleep(wait)
    return None, f"gave up after {REQUEST_TRIES} tries"


async def fetch_code_session(session: PageSession, org: str, conv_uuid: str) -> dict | None:
    js = CODE_SESSIONS_JS.replace("__ORG__", json.dumps(org)).replace("__UUID__", json.dumps(conv_uuid))
    listing, _ = await _fetch_json(session, js, f"{conv_uuid[:8]} code")
    if not isinstance(listing, dict):
        return None
    sessions = [s for s in (listing.get("data") or []) if isinstance(s, dict) and s.get("id")]
    if not sessions:
        return None
    sessions.sort(key=lambda s: str(s.get("created_at") or ""))
    sess = sessions[-1]
    events: list[dict] = []
    after: str | None = None
    for _ in range(200):
        ev_js = (
            CODE_EVENTS_JS.replace("__ORG__", json.dumps(org))
            .replace("__SID__", json.dumps(sess["id"]))
            .replace("__AFTER__", json.dumps(after or ""))
        )
        page_data, _ = await _fetch_json(session, ev_js, f"{conv_uuid[:8]} events")
        if not isinstance(page_data, dict):
            break
        batch = [e for e in (page_data.get("data") or []) if isinstance(e, dict)]
        events.extend(batch)
        if not page_data.get("has_more") or not page_data.get("last_id") or not batch:
            break
        after = str(page_data["last_id"])
    events.sort(key=lambda e: int(e.get("sequence_num") or 0))
    return {"session": sess, "events": events}


async def fetch_server_chats(
    page: dict, org: str, index: dict, only: list[str], root: Path
) -> tuple[list[tuple[str, Any]], list[str], int]:
    session = PageSession(page["webSocketDebuggerUrl"])
    await session.open()
    records: list[tuple[str, Any]] = []
    failed: list[str] = []
    try:
        listing = await session.call_json(SERVER_LIST_JS.replace("__ORG__", json.dumps(org)))
        if listing["status"] != 200:
            raise SourceError(f"conversation list returned HTTP {listing['status']}")
        remote = [c for c in json.loads(listing["text"]) if isinstance(c, dict) and c.get("uuid")]
        todo = [
            c["uuid"]
            for c in remote
            if (
                c["uuid"] not in index
                or index[c["uuid"]].get("updated_at") != c.get("updated_at")
                or not has_server_copy(root, index[c["uuid"]])
            )
            and (not only or any(c["uuid"].startswith(p) for p in only))
        ]
        print(f"    server lists {len(remote)} chats; {len(todo)} new or changed", flush=True)
        for i, uuid in enumerate(todo, 1):
            js = SERVER_GET_JS.replace("__ORG__", json.dumps(org)).replace("__UUID__", json.dumps(uuid))
            conv, err = await _fetch_json(session, js, uuid[:8])
            if err:
                failed.append(f"{uuid}: {err}")
            else:
                if isinstance(conv, dict) and has_prepare_session(conv):
                    code_sess = await fetch_code_session(session, org, uuid)
                    if code_sess is not None:
                        conv["code_session"] = code_sess
                records.append((uuid, conv))
            if i % 20 == 0:
                print(f"    fetched {i}/{len(todo)}", flush=True)
            await asyncio.sleep(SERVER_DELAY)
        return records, failed, len(remote)
    finally:
        await session.close()


async def media_call(session: PageSession, org: str, conv_uuid: str, how: str, ref: str) -> dict:
    if how == "wiggle":
        url = f"/api/organizations/{org}/conversations/{conv_uuid}/wiggle/download-file?path={url_quote(ref, safe='/')}"
    else:
        url = f"/api/{org}/files/{ref}"
    js = FILE_GET_JS.replace("__URL__", json.dumps(url)).replace("__MAX__", str(MEDIA_MAX_BYTES))
    res: dict = {"status": 0}
    for attempt in range(1, REQUEST_TRIES + 1):
        try:
            res = await session.call_json(js)
        except RETRYABLE:
            res = {"status": 0}
            await session.reconnect()
        if res["status"] in (200, 400, 401, 403, 404):
            return res
        wait = float(res.get("retry") or 2**attempt)
        await asyncio.sleep(wait)
    return {"status": res["status"]}


async def download_media(
    session: PageSession, org: str, root: Path, index: dict, only: list[str], retry_missing: bool
) -> tuple[int, int, int]:
    art = root / "artifacts"
    manifest_path = art / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    plans: dict[str, dict] = {}
    for raw in sorted((root / "raw").glob("*.json")):
        try:
            record = json.loads(raw.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        conv = find_conversation(record)
        if conv is None:
            continue
        cu = str(conv.get("uuid") or raw.stem)
        if only and not any(cu.startswith(p) for p in only):
            continue
        plans[cu] = plan_chat(conv)

    todo = [
        (cu, sub, how, ref)
        for cu, p in plans.items()
        for sub, (how, ref) in p["jobs"].items()
        if not (
            manifest.get(f"{cu}/{sub}", {}).get("status") == "ok"
            or (manifest.get(f"{cu}/{sub}", {}).get("status") in (404, "none") and not retry_missing)
        )
    ]

    for cu, p in plans.items():
        for rel, text in p["widgets"] + p["attachments"] + p.get("files", []):
            target = safe_target(art / cu, rel)
            write_if_changed(target, text)

    ok = bad = 0
    try:
        for i, (cu, sub, how, ref) in enumerate(todo, 1):
            key = f"{cu}/{sub}"
            if how == "none":
                manifest[key] = {"status": "none", "note": ref}
                bad += 1
                continue
            avail = available_kb()
            if avail < MEDIA_MIN_AVAILABLE_KB:
                print(f"      stopping: only {avail // 1024} MiB available", flush=True)
                break
            res = await media_call(session, org, cu, how, ref)
            if res["status"] == 200 and "b64" in res:
                data = base64.b64decode(res["b64"])
                target = safe_target(art, f"{cu}/{sub}")
                if how == "files" and not Path(sub).suffix and res.get("type") in MEDIA_EXT:
                    target = target.with_name(target.name + MEDIA_EXT[res["type"]])
                elif how == "files" and res.get("type") == "image/webp" and not sub.endswith(".webp"):
                    target = target.with_name(target.name + ".webp")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                manifest[key] = {
                    "status": "ok",
                    "file": target.relative_to(art.resolve()).as_posix(),
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "source": ref,
                }
                ok += 1
            elif res.get("skipped"):
                manifest[key] = {"status": "none", "source": ref, "note": f"skipped: > {MEDIA_MAX_BYTES} bytes"}
                bad += 1
            else:
                manifest[key] = {"status": res["status"], "source": ref}
                bad += 1
            if i % 25 == 0:
                art.mkdir(parents=True, exist_ok=True)
                atomic_write(manifest_path, json_text(manifest, sort_keys=True))
            await asyncio.sleep(MEDIA_DELAY)
    finally:
        art.mkdir(parents=True, exist_ok=True)
        atomic_write(manifest_path, json_text(manifest, sort_keys=True))

    lines = ["# Artifacts", ""]
    for cu, p in sorted(plans.items(), key=lambda kv: str(index.get(kv[0], {}).get("updated_at", "")), reverse=True):
        entries = [(sub, manifest.get(f"{cu}/{sub}", {})) for sub in p["jobs"]]
        extracted = p["widgets"] + p["attachments"] + p.get("files", [])
        if not (entries or extracted or p["links"]):
            continue
        meta = index.get(cu, {})
        lines += [f"## {meta.get('title', cu)}", "", f"Chat: [{Path(meta.get('md', '')).name}](../{meta.get('md', '')})", ""]
        for sub, e in sorted(entries):
            if e.get("status") == "ok":
                lines.append(f"- [{sub}]({url_quote(cu + '/' + e['file'].split('/', 1)[1])}) ({e['bytes']} bytes)")
            else:
                lines.append(f"- {sub} — unavailable ({e.get('status', 'not fetched')})")
        lines += [f"- [{rel}]({url_quote(cu + '/' + rel)}) (extracted)" for rel, _ in extracted]
        lines += [f"- {u}" for u in p["links"]]
        lines.append("")
    write_if_changed(art / "INDEX.md", "\n".join(lines) + "\n")
    return len(todo), ok, bad
