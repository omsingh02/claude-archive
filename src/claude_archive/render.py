"""Conversation extraction and Markdown rendering."""

from __future__ import annotations

import dataclasses
import json
import re
import time
from pathlib import Path
from typing import Any

from .util import MAX_TOOL_OUTPUT, SENDER_NAMES, as_list, json_text, safe_name, short_date, short_id, slugify


def front_matter(fields: dict[str, Any]) -> list[str]:
    body = [
        f"{key}: {json.dumps(value, ensure_ascii=False)}"
        for key, value in fields.items()
        if value not in (None, "")
    ]
    return ["---", *body, "---", ""]


def fence(text: str, lang: str = "") -> list[str]:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    mark = "`" * max(3, longest + 1)
    return [mark + lang, *text.rstrip("\n").splitlines(), mark]


def quote(text: str) -> list[str]:
    return [("> " + line) if line.strip() else ">" for line in text.splitlines()]


def flatten_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(flatten_text(item) for item in content)
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        if "content" in content:
            return flatten_text(content["content"])
        return json.dumps(content, ensure_ascii=False, indent=2)
    return str(content)


def find_conversation(obj: Any, depth: int = 0) -> dict | None:
    if depth > 4 or not isinstance(obj, dict):
        return None
    if isinstance(obj.get("chat_messages"), list) or isinstance(obj.get("messages"), list):
        return obj
    for wrapper in ("tree", "sample", "conversation", "data", "value"):
        if wrapper in obj:
            found = find_conversation(obj[wrapper], depth + 1)
            if found is not None:
                return found
    return None


def code_session_messages(conv: dict) -> tuple[list[dict], int]:
    code_sess = conv.get("code_session")
    if not isinstance(code_sess, dict):
        return [], 0
    events = sorted(as_list(code_sess.get("events")), key=lambda e: int(e.get("sequence_num") or 0) if isinstance(e, dict) else 0)
    msgs: list[dict] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        when = str(ev.get("created_at") or "")
        if kind == "user":
            msg = payload.get("message") if isinstance(payload.get("message"), dict) else {}
            blocks = as_list(msg.get("content"))
            if blocks and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
                if not msgs or msgs[-1]["sender"] != "assistant":
                    msgs.append({"sender": "assistant", "created_at": when, "content": []})
                msgs[-1]["content"].extend(blocks)
            else:
                kept = [
                    b for b in blocks
                    if not (isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").lstrip().startswith("<system-reminder>"))
                ]
                content = kept if kept else blocks
                if content or isinstance(msg.get("content"), str):
                    msgs.append({
                        "sender": "human",
                        "created_at": when,
                        "content": content if isinstance(msg.get("content"), list) else [],
                        "text": msg.get("content") if isinstance(msg.get("content"), str) else "",
                        "files": as_list(payload.get("file_attachments")),
                    })
        elif kind == "assistant":
            msg = payload.get("message") if isinstance(payload.get("message"), dict) else {}
            blocks = as_list(msg.get("content"))
            if blocks:
                if not msgs or msgs[-1]["sender"] != "assistant":
                    msgs.append({"sender": "assistant", "created_at": when, "content": []})
                msgs[-1]["content"].extend(blocks)
        elif kind == "result" and payload.get("is_error"):
            err_text = str(payload.get("result") or "").strip()
            if err_text:
                if not msgs or msgs[-1]["sender"] != "assistant":
                    msgs.append({"sender": "assistant", "created_at": when, "content": []})
                if not any(isinstance(b, dict) and b.get("type") == "text" and err_text in str(b.get("text") or "") for b in msgs[-1]["content"]):
                    msgs[-1]["content"].append({"type": "text", "text": f"*(session error: {err_text})*"})
    return msgs, len(events)


def select_messages(conv: dict, all_branches: bool) -> tuple[list[dict], str]:
    cs_msgs, ev_count = code_session_messages(conv)
    if cs_msgs:
        return cs_msgs, f"code session, {len(cs_msgs)} messages ({ev_count} events)"
    raw_msgs = conv.get("chat_messages") if isinstance(conv.get("chat_messages"), list) else conv.get("messages")
    stored = [m for m in (raw_msgs or []) if isinstance(m, dict)]
    if all_branches or not stored:
        return stored, f"all {len(stored)} stored messages"
    by_id = {m["uuid"]: m for m in stored if isinstance(m.get("uuid"), str)}
    leaf = conv.get("current_leaf_message_uuid")
    if (not leaf or leaf not in by_id) and stored:
        for candidate in reversed(stored):
            cid = candidate.get("uuid")
            if cid and cid in by_id:
                leaf = cid
                break
    if isinstance(leaf, str) and leaf in by_id:
        chain: list[dict] = []
        seen: set[str] = set()
        cur: Any = leaf
        while isinstance(cur, str) and cur in by_id and cur not in seen:
            seen.add(cur)
            chain.append(by_id[cur])
            cur = by_id[cur].get("parent_message_uuid")
        chain.reverse()
        return chain, f"active branch, {len(chain)} of {len(stored)} stored messages"
    return stored, f"stored order, {len(stored)} messages (no branch pointer found)"


def file_label(f: dict) -> str:
    name = f.get("file_name") or f.get("name") or "unnamed"
    size = f.get("size_bytes") or f.get("file_size")
    return f"`{name}`" + (f" ({size} bytes)" if size else "")


def render_thinking(block: dict) -> list[str]:
    steps = []
    for s in as_list(block.get("summaries")):
        if isinstance(s, dict) and str(s.get("summary") or "").strip():
            steps.append(" ".join(str(s["summary"]).split()))
    text = str(block.get("thinking") or "").strip()
    if not steps and not text:
        return []
    out = ["> **Thinking**"] + [f"> - {step}" for step in steps]
    if steps and text:
        out.append(">")
    if text:
        out += quote(text)
    return out + [""]


def render_tool_use(block: dict) -> list[str]:
    name = str(block.get("name") or "tool")
    inp = block["input"] if isinstance(block.get("input"), dict) else {}
    desc = " ".join(str(inp.get("description") or "").split())
    out = [f"**Tool call:** `{name}`" + (f" — {desc}" if desc else ""), ""]
    if isinstance(inp.get("file_text"), str) or (isinstance(inp.get("content"), str) and isinstance(inp.get("file_path"), str)):
        path = str(inp.get("path") or inp.get("file_path") or "")
        body = inp["file_text"] if isinstance(inp.get("file_text"), str) else inp["content"]
        if path:
            out += [f"`{path}`", ""]
        out += fence(body, Path(path).suffix.lstrip(".") if path else "")
    elif isinstance(inp.get("new_string"), str) and isinstance(inp.get("file_path"), str):
        path = str(inp["file_path"])
        lang = Path(path).suffix.lstrip(".")
        out += [f"`{path}`", ""]
        if isinstance(inp.get("old_string"), str):
            out += fence(inp["old_string"], lang) + [""]
        out += fence(inp["new_string"], lang)
    elif isinstance(inp.get("command"), str):
        out += fence(inp["command"], "bash")
    else:
        out += fence(json.dumps(inp, ensure_ascii=False, indent=2), "json")
    return out + [""]


def render_tool_result(block: dict) -> list[str]:
    name = str(block.get("name") or "").strip()
    text = flatten_text(block.get("content"))
    note = ""
    stripped = text.strip()
    if stripped.startswith("{") and ("stdout" in stripped or "returncode" in stripped):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            parts = [str(data.get("stdout") or "").rstrip()]
            if data.get("stderr"):
                parts.append("[stderr]\n" + str(data["stderr"]).rstrip())
            text = "\n".join(p for p in parts if p)
            if data.get("returncode") is not None:
                note = f"exit code {data['returncode']}"
    if len(text) > MAX_TOOL_OUTPUT:
        text = text[:MAX_TOOL_OUTPUT] + "\n[... truncated here; the full output is in raw/]"
    label = "Tool result" + (f": `{name}`" if name else "") + (" (error)" if block.get("is_error") else "")
    head = f"**{label}**" + (f" — {note}" if note else "")
    return [head, ""] + fence(text or "(no output)", "text") + [""]


def render_block(block: Any) -> list[str]:
    if not isinstance(block, dict):
        return fence(json.dumps(block, ensure_ascii=False, indent=2), "json") + [""]
    kind = block.get("type")
    if kind == "text":
        text = str(block.get("text") or "").rstrip()
        return [text, ""] if text.strip() else []
    if kind == "thinking":
        return render_thinking(block)
    if kind == "tool_use":
        return render_tool_use(block)
    if kind == "tool_result":
        return render_tool_result(block)
    label = kind or "unknown"
    return [f"**[{label} block]**", ""] + fence(json.dumps(block, ensure_ascii=False, indent=2), "json") + [""]


def render_message(msg: dict, number: int) -> list[str]:
    sender = str(msg.get("sender") or "").lower()
    who = SENDER_NAMES.get(sender, sender or "unknown")
    when = str(msg.get("created_at") or "")
    out = [f"### [{number}] {who}" + (f" — {when}" if when else ""), ""]
    blocks = msg.get("content")
    if isinstance(blocks, list) and blocks:
        for block in blocks:
            out += render_block(block)
    elif isinstance(msg.get("text"), str) and msg["text"].strip():
        out += [msg["text"].rstrip(), ""]
    labels: list[str] = []
    for f in as_list(msg.get("files")) + as_list(msg.get("attachments")) + as_list(msg.get("files_v2")):
        if isinstance(f, dict) and file_label(f) not in labels:
            labels.append(file_label(f))
    if labels:
        out += ["**Attachments:** " + ", ".join(labels), ""]
    if len(out) == 2:
        out += ["*(empty message)*", ""]
    return out


def render_chat(title: str, meta: dict[str, Any], messages: list[dict]) -> str:
    lines = front_matter({"title": title, **meta}) + [f"# {title}", ""]
    for number, msg in enumerate(messages, 1):
        lines += render_message(msg, number)
    return "\n".join(lines).rstrip() + "\n"


@dataclasses.dataclass
class Chat:
    key: str
    uuid: str
    title: str
    created: str
    updated: str
    model: str
    count: int
    branch: str
    markdown: str
    raw_text: str
    md_rel: str
    raw_rel: str


def to_iso_timestamp(val: Any) -> str:
    if not val:
        return ""
    s = str(val).strip()
    if s.isdigit():
        try:
            ts = float(s)
            if ts > 1e11:
                ts /= 1000.0
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        except (OSError, OverflowError, ValueError):
            pass
    return s


def build_chat(key: str, record: Any, all_branches: bool) -> Chat | None:
    conv = find_conversation(record)
    if conv is None:
        return None
    uuid = str(
        conv.get("uuid")
        or conv.get("conversationUuid")
        or (isinstance(record, dict) and (record.get("uuid") or record.get("conversationUuid")))
        or key
    )
    name = (
        conv.get("name")
        or conv.get("title")
        or (isinstance(record, dict) and (record.get("name") or record.get("title")))
    )
    messages, branch = select_messages(conv, all_branches)
    if not name and messages:
        for m in messages:
            if str(m.get("sender") or "").lower() in ("human", "user"):
                text = ""
                blocks = m.get("content")
                if isinstance(blocks, list):
                    for b in blocks:
                        if isinstance(b, dict) and b.get("type") == "text":
                            text += b.get("text", "") + " "
                elif isinstance(m.get("text"), str):
                    text = m["text"]
                text = " ".join(text.split()).strip()
                if text:
                    name = text[:80]
                    break
    title = " ".join(str(name or "").split())[:200] or "Untitled chat"
    created = to_iso_timestamp(
        conv.get("created_at")
        or (isinstance(record, dict) and record.get("created_at"))
        or (messages and messages[0].get("created_at"))
        or ""
    )
    updated = to_iso_timestamp(
        conv.get("updated_at")
        or (isinstance(record, dict) and (record.get("updated_at") or record.get("conversationUpdatedAt")))
        or (messages and messages[-1].get("updated_at"))
        or created
    )
    model = str(conv.get("model") or (isinstance(record, dict) and record.get("model")) or "")
    meta = {
        "uuid": uuid, "created": created, "updated": updated, "model": model,
        "messages": len(messages), "branch": branch,
    }
    return Chat(
        key=key,
        uuid=uuid,
        title=title,
        created=created,
        updated=updated,
        model=model,
        count=len(messages),
        branch=branch,
        markdown=render_chat(title, meta, messages),
        raw_text=json_text(record),
        md_rel=f"chats/{short_date(created or updated)}_{slugify(title)}_{short_id(uuid)}.md",
        raw_rel=f"raw/{safe_name(uuid)}.json",
    )


def build_all(records: list[tuple[str, Any]], all_branches: bool) -> tuple[list[Chat], list[tuple[str, Any]]]:
    chats: dict[str, Chat] = {}
    unparsed: list[tuple[str, Any]] = []
    for key, record in records:
        chat = build_chat(key, record, all_branches)
        if chat is None:
            unparsed.append((key, record))
        elif chat.uuid not in chats or chat.updated >= chats[chat.uuid].updated:
            chats[chat.uuid] = chat
    return list(chats.values()), unparsed
