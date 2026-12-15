"""Chrome DevTools Protocol connection and IndexedDB extraction."""

from __future__ import annotations

import asyncio
import contextlib
import json
import urllib.request
from typing import Any

from .util import BATCH_ATTEMPTS, SourceError, log

try:
    import websockets
    from websockets.exceptions import WebSocketException
except ImportError:
    websockets = None  # type: ignore[assignment]
    WebSocketException = OSError  # type: ignore[misc,assignment]

RETRYABLE = (SourceError, OSError, WebSocketException, asyncio.TimeoutError, ValueError)
ORG_JS = "(document.cookie.match(/(?:^|; )lastActiveOrg=([^;]+)/) || [])[1] || ''"

PROBE_JS = """
(async () => {
  const DB = __DB__, STORE = __STORE__;
  const names = indexedDB.databases ? (await indexedDB.databases()).map(d => d.name) : null;
  if (names && !names.includes(DB)) return JSON.stringify({ found: false, databases: names });
  const db = await new Promise((resolve, reject) => {
    const req = indexedDB.open(DB);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject('open failed: ' + String(req.error));
    req.onblocked = () => reject('database is blocked');
  });
  try {
    const stores = Array.from(db.objectStoreNames);
    let keys = [], skipped = 0;
    if (stores.includes(STORE)) {
      const all = await new Promise((resolve, reject) => {
        const req = db.transaction(STORE, 'readonly').objectStore(STORE).getAllKeys();
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject('getAllKeys failed: ' + String(req.error));
      });
      keys = all.filter(k => typeof k === 'string' || typeof k === 'number');
      skipped = all.length - keys.length;
    }
    return JSON.stringify({ found: true, version: db.version, stores, keys, skipped });
  } finally {
    db.close();
  }
})()
"""

BATCH_JS = """
(async () => {
  const DB = __DB__, STORE = __STORE__, KEYS = __KEYS__;
  const plain = (_key, v) => {
    if (v instanceof Date) return v.toISOString();
    if (typeof v === 'bigint') return v.toString();
    if (v instanceof ArrayBuffer) return { __arraybuffer__: v.byteLength };
    if (ArrayBuffer.isView(v)) return { __typedarray__: v.constructor.name, length: v.length };
    return v;
  };
  const db = await new Promise((resolve, reject) => {
    const req = indexedDB.open(DB);
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject('open failed: ' + String(req.error));
    req.onblocked = () => reject('database is blocked');
  });
  try {
    const tx = db.transaction(STORE, 'readonly');
    const store = tx.objectStore(STORE);
    const pending = KEYS.map((k) => {
      const r = store.get(k);
      r.onerror = (e) => e.preventDefault();
      return [k, r];
    });
    await new Promise((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onabort = () => reject('transaction aborted: ' + String(tx.error));
    });
    return JSON.stringify(pending.map(([k, r]) => {
      if (r.error) return [k, null, String(r.error)];
      try {
        const s = JSON.stringify(r.result, plain);
        return [k, s === undefined ? null : s, null];
      } catch (e) {
        return [k, null, String(e)];
      }
    }));
  } finally {
    db.close();
  }
})()
"""

META_JS = """
(async () => {
  try {
    const db = await new Promise((resolve, reject) => {
      const req = indexedDB.open('keyval-store');
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject('open failed: ' + String(req.error));
    });
    try {
      const tx = db.transaction('keyval', 'readonly');
      const val = await new Promise((resolve, reject) => {
        const req = tx.objectStore('keyval').get('react-query-cache');
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject('get failed: ' + String(req.error));
      });
      if (!val || !val.clientState) return '{}';
      const res = {};
      for (const q of val.clientState.queries || []) {
        if (q.queryKey && q.queryKey[0] === 'chat_conversation_list') {
          const pages = q.state?.data?.pages ? q.state.data.pages : (q.state?.data?.data ? [q.state.data] : []);
          for (const p of pages) {
            const items = Array.isArray(p) ? p : (p.data || []);
            for (const c of items) {
              if (c && c.uuid) {
                res[c.uuid] = {
                  name: c.name, model: c.model, created_at: c.created_at,
                  updated_at: c.updated_at, current_leaf_message_uuid: c.current_leaf_message_uuid
                };
              }
            }
          }
        }
      }
      return JSON.stringify(res);
    } finally {
      db.close();
    }
  } catch (e) {
    return '{}';
  }
})()
"""


def list_targets(host: str, port: int) -> list[dict]:
    url = f"http://{host}:{port}/json/list"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError) as err:
        raise SourceError(
            f"cannot reach browser debugging port at {url} ({err}); start browser with --remote-debugging-port={port}"
        ) from err
    return [t for t in targets if isinstance(t, dict)]


def candidate_pages(host: str, port: int) -> list[dict]:
    pages = [
        t for t in list_targets(host, port)
        if t.get("type") in ("page", "webview")
        and t.get("webSocketDebuggerUrl")
        and not str(t.get("url", "")).startswith(("devtools://", "chrome://"))
    ]
    pages.sort(key=lambda t: 0 if "claude.ai" in str(t.get("url", "")) else 1)
    return pages


def probe_js(db: str, store: str) -> str:
    return PROBE_JS.replace("__DB__", json.dumps(db)).replace("__STORE__", json.dumps(store))


def batch_js(db: str, store: str, keys: list) -> str:
    return (
        BATCH_JS.replace("__DB__", json.dumps(db))
        .replace("__STORE__", json.dumps(store))
        .replace("__KEYS__", json.dumps(keys))
    )


class PageSession:
    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self.ws: Any = None
        self._ids = 0

    async def open(self) -> None:
        self.ws = await websockets.connect(self.ws_url, max_size=None, ping_interval=None, close_timeout=5)

    async def close(self) -> None:
        if self.ws is not None:
            with contextlib.suppress(OSError, WebSocketException):
                await self.ws.close()
            self.ws = None

    async def reconnect(self) -> None:
        await self.close()
        await self.open()

    async def evaluate(self, expression: str, timeout: float = 120.0) -> Any:
        if self.ws is None:
            raise SourceError("browser connection is closed")
        self._ids += 1
        msg_id = self._ids
        await self.ws.send(
            json.dumps({
                "id": msg_id,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "awaitPromise": True, "returnByValue": True},
            })
        )
        while True:
            reply = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=timeout))
            if reply.get("id") != msg_id:
                continue
            if "error" in reply:
                raise SourceError(f"DevTools error: {reply['error'].get('message')}")
            result = reply.get("result", {})
            if "exceptionDetails" in result:
                details = result["exceptionDetails"]
                exc = details.get("exception") or {}
                reason = exc.get("description") or exc.get("value") or details.get("text")
                raise SourceError(f"page script failed: {reason}")
            return result.get("result", {}).get("value")

    async def call_json(self, expression: str) -> Any:
        value = await self.evaluate(expression)
        if not isinstance(value, str):
            raise SourceError("the page returned nothing")
        return json.loads(value)


async def read_chunk(session: PageSession, db: str, store: str, chunk: list) -> list | None:
    for attempt in range(1, BATCH_ATTEMPTS + 1):
        try:
            rows = await session.call_json(batch_js(db, store, chunk))
            if isinstance(rows, list):
                return rows
            raise SourceError("unexpected reply while reading records")
        except RETRYABLE as err:
            log(f"  records starting at {chunk[0]!r}: attempt {attempt}/{BATCH_ATTEMPTS} failed: {err}")
            if attempt < BATCH_ATTEMPTS:
                await asyncio.sleep(attempt)
                try:
                    await session.reconnect()
                except RETRYABLE:
                    pass
    return None


async def fetch_live(
    host: str, port: int, db: str, store: str, batch: int, pages: list[dict] | None = None
) -> tuple[list[tuple[str, Any]], list[str], str]:
    if websockets is None:
        raise SourceError("live browser mode requires the websockets package: pip install websockets")

    session, info, chosen = None, None, ""
    last_error = "no page tabs are open"
    for page in (candidate_pages(host, port) if pages is None else pages):
        candidate = PageSession(page["webSocketDebuggerUrl"])
        try:
            await candidate.open()
            probe = await candidate.call_json(probe_js(db, store))
        except RETRYABLE as err:
            last_error = str(err)
            await candidate.close()
            continue
        if isinstance(probe, dict) and probe.get("found") and store in probe.get("stores", []):
            session, info, chosen = candidate, probe, str(page.get("url", ""))
            break
        last_error = f"no '{db}' database in tab {str(page.get('url', ''))[:60]!r}"
        await candidate.close()

    if session is None or info is None:
        raise SourceError(f"no open tab has '{db}/{store}' ({last_error})")

    try:
        keys = [k for k in info.get("keys", []) if isinstance(k, (str, int))]
        log(f"Browser tab: {chosen[:80]}  (db v{info.get('version')}, {len(keys)} cached records)")
        meta_map: dict[str, dict[str, Any]] = {}
        try:
            meta_val = await session.call_json(META_JS)
            if isinstance(meta_val, dict):
                meta_map = meta_val
        except RETRYABLE:
            pass

        records: list[tuple[str, Any]] = []
        failures: list[str] = []
        for start in range(0, len(keys), batch):
            chunk = keys[start : start + batch]
            rows = await read_chunk(session, db, store, chunk)
            if rows is None:
                failures.extend(str(k) for k in chunk)
                continue
            for key, text, err in rows:
                if err or text is None:
                    failures.append(f"{key}: {err or 'no value'}")
                    continue
                try:
                    rec = json.loads(text)
                    if isinstance(rec, dict):
                        rec_uuid = str(rec.get("conversationUuid") or rec.get("uuid") or key)
                        meta = meta_map.get(rec_uuid) or meta_map.get(str(key))
                        if meta:
                            for mk, mv in meta.items():
                                if mv is not None:
                                    rec.setdefault(mk, mv)
                                    if isinstance(rec.get("tree"), dict):
                                        rec["tree"].setdefault(mk, mv)
                    records.append((str(key), rec))
                except ValueError as parse_err:
                    failures.append(f"{key}: invalid JSON ({parse_err})")
        return records, failures, f"browser {host}:{port}"
    finally:
        await session.close()


async def open_accounts(host: str, port: int) -> dict[str, dict]:
    accounts: dict[str, dict] = {}
    for page in candidate_pages(host, port):
        if "claude.ai" not in str(page.get("url", "")):
            continue
        session = PageSession(page["webSocketDebuggerUrl"])
        try:
            await session.open()
            org = str(await session.evaluate(ORG_JS) or "")
        except RETRYABLE as err:
            print(f"skipping tab {page['id'][:8]}: {err}", flush=True)
            continue
        finally:
            await session.close()
        if org:
            accounts.setdefault(org, page)
        else:
            print(f"skipping tab {page['id'][:8]}: no lastActiveOrg cookie", flush=True)
    return accounts
