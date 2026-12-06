# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
#
# Copyright (c) 2026 Square Beret

"""Traffic capture (CR24): the exact bytes of each relayed connection, for diagnosis.

Off by default. While on, every byte a relayed connection carries is written in all four directions
(``from_codie``, ``to_server``, ``from_server``, ``to_codie``, plus ``*_eof`` when a side closes) as JSON
lines, one file per day (``YYYYMMDD.jsonl``) in Open27's own folder. Bytes are stored as latin-1 text so they
come back exactly. Writing happens on a background thread so streaming is never slowed. Days older than
``keep_days`` are removed, and capture stops (and says so) at the per-day or total size cap.

The captured content includes CODIE's character prompt, chat history and replies: it stays on this computer.
"""

from __future__ import annotations

import collections
import datetime
import html
import json
import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

DAY_CAP = 64 * 1024 * 1024
TOTAL_CAP = 256 * 1024 * 1024
KEEP_DAYS = 7
DIRECTIONS = ("from_codie", "to_server", "from_server", "to_codie")


class TrafficCapture:
    def __init__(self, folder: str | Path, enabled: Callable[[], bool], *, day_cap: int = DAY_CAP,
                 total_cap: int = TOTAL_CAP, keep_days: int = KEEP_DAYS) -> None:
        self.folder = Path(folder)
        self.enabled = enabled
        self.day_cap, self.total_cap, self.keep_days = day_cap, total_cap, keep_days
        self.full = False
        self._queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._sizes: dict[str, int] | None = None  # file name -> bytes, read once, then kept up to date

    # ----- recording ---------------------------------------------------------
    def active(self) -> bool:
        """Capture new connections? On, and not stopped at a cap."""
        try:
            return bool(self.enabled()) and not self.full
        except Exception:
            return False

    def wrap(self, reader: Any, writer: Any, up_reader: Any, up_writer: Any, peer: str) -> tuple[Any, Any, Any, Any]:
        """The four streams of one relayed connection, recording what passes through them."""
        conn = uuid.uuid4().hex[:8]
        self.record(conn, "open", f"peer {peer}".encode())
        return (_Reader(reader, self, conn, "from_codie"), _Writer(writer, self, conn, "to_codie"),
                _Reader(up_reader, self, conn, "from_server"), _Writer(up_writer, self, conn, "to_server"))

    def record(self, conn: str, direction: str, data: bytes) -> None:
        if not data or self.full:
            return
        line = json.dumps({"t": round(time.time(), 3), "conn": conn, "dir": direction, "len": len(data),
                           "data": data.decode("latin-1")})
        self._start()
        self._queue.put((time.strftime("%Y%m%d"), line))

    def _start(self) -> None:
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._write_loop, daemon=True, name="open27-capture")
                self._worker.start()

    def _write_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                day, line = item
                self._append(day, line + "\n")
            except Exception:
                pass
            finally:
                self._queue.task_done()

    def _append(self, day: str, text: str) -> None:
        with self._lock:
            sizes = self._known_sizes()
            name = day + ".jsonl"
            size = len(text.encode("utf-8"))
            if sizes.get(name, 0) + size > self.day_cap or sum(sizes.values()) + size > self.total_cap:
                self.full = True
                return
            self.folder.mkdir(parents=True, exist_ok=True)
            if name not in sizes:
                self._prune(sizes, day)
            with open(self.folder / name, "a", encoding="utf-8") as handle:
                handle.write(text)
            sizes[name] = sizes.get(name, 0) + size

    def _known_sizes(self) -> dict[str, int]:
        if self._sizes is None:
            self._sizes = {p.name: p.stat().st_size for p in self._files()}
        return self._sizes

    def _prune(self, sizes: dict[str, int], today: str) -> None:
        """Remove day files older than ``keep_days`` (called when a new day's file starts)."""
        cutoff = (datetime.datetime.strptime(today, "%Y%m%d") - datetime.timedelta(days=self.keep_days)).strftime("%Y%m%d")
        for name in list(sizes):
            if name[:8] <= cutoff:
                (self.folder / name).unlink(missing_ok=True)
                sizes.pop(name, None)

    def flush(self, timeout: float = 5.0) -> None:
        """Wait until everything recorded so far is on disk."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.01)

    def close(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            self._queue.put(None)
            self._worker.join(timeout=5)

    # ----- what's held -------------------------------------------------------
    def _files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        return sorted(p for p in self.folder.glob("*.jsonl") if p.name[:8].isdigit())

    def status(self) -> dict[str, Any]:
        self.flush()
        files = self._files()
        return {"enabled": bool(self.enabled()), "full": self.full, "bytes": sum(p.stat().st_size for p in files),
                "days": [p.name[:8] for p in files], "day_cap": self.day_cap, "total_cap": self.total_cap,
                "keep_days": self.keep_days}

    def delete_all(self) -> int:
        """Remove every capture file; capturing can start again (a cap stop is cleared)."""
        self.flush()
        with self._lock:
            files = self._files()
            for p in files:
                p.unlink(missing_ok=True)
            self._sizes = {}
            self.full = False
        return len(files)

    def entries(self, day: str | None = None) -> list[dict[str, Any]]:
        self.flush()
        files = self._files()
        if day:
            files = [p for p in files if p.name[:8] == day]
        elif files:
            files = files[-1:]
        out = []
        for p in files:
            with open(p, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        return out

    def review_html(self, day: str | None = None, limit: int = 200) -> str:
        return build_review(self.entries(day), limit=limit)


class _Writer:
    def __init__(self, inner: Any, capture: TrafficCapture, conn: str, direction: str) -> None:
        self._inner, self._capture, self._conn, self._dir = inner, capture, conn, direction

    def write(self, data: bytes) -> None:
        self._capture.record(self._conn, self._dir, data)
        self._inner.write(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _Reader:
    def __init__(self, inner: Any, capture: TrafficCapture, conn: str, direction: str) -> None:
        self._inner, self._capture, self._conn, self._dir = inner, capture, conn, direction

    async def read(self, n: int = -1) -> bytes:
        data = await self._inner.read(n)
        if data:
            self._capture.record(self._conn, self._dir, data)
        else:
            self._capture.record(self._conn, self._dir + "_eof", b"<eof>")
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# ----- review page -----------------------------------------------------------------------------------------
def _joined(es: list[dict[str, Any]], direction: str) -> bytes:
    return "".join(e["data"] for e in es if e["dir"] == direction).encode("latin-1")


def _split_http(raw: bytes) -> tuple[str, bytes]:
    head, _, body = raw.partition(b"\r\n\r\n")
    return head.decode("latin-1"), body


def _dechunk(body: bytes) -> tuple[bytes, bool]:
    out, pos = b"", 0
    try:
        while True:
            eol = body.index(b"\r\n", pos)
            n = int(body[pos:eol].split(b";")[0], 16)
            pos = eol + 2
            if n == 0:
                return out, True
            out += body[pos:pos + n]
            pos += n + 2
    except (ValueError, IndexError):
        return out, False


def _clock(t: float) -> str:
    return datetime.datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:12]


def _reply(resp_head: str, resp_body: bytes) -> tuple[list[str], str, list[Any], Any, bool, bool]:
    """Pieces, text, tool calls, finish reason, chunked, complete."""
    pieces: list[str] = []
    text, finish, tool_calls = "", None, []
    chunked = "chunked" in resp_head.lower()
    body, complete = _dechunk(resp_body) if chunked else (resp_body, True)
    if "event-stream" in resp_head.lower():
        for event in body.decode("utf-8", "replace").split("\n\n"):
            if not event.startswith("data: {"):
                continue
            try:
                d = json.loads(event[6:])
            except ValueError:
                continue
            choice = (d.get("choices") or [{}])[0]
            delta = choice.get("delta") or {}
            if delta.get("content"):
                pieces.append(delta["content"])
                text += delta["content"]
            if delta.get("tool_calls"):
                pieces.append("[tool call]")  # a whole tool call can arrive as one piece with no text
            tool_calls.extend(delta.get("tool_calls") or [])
            finish = choice.get("finish_reason") or finish
    else:
        try:
            d = json.loads(body)
            message = d["choices"][0]["message"]
            text = message.get("content") or ""
            tool_calls = message.get("tool_calls") or []
            finish = d["choices"][0].get("finish_reason")
        except (ValueError, KeyError, IndexError, TypeError):
            pass
    return pieces, text, tool_calls, finish, chunked, complete


_SECRET_HEADERS = ("authorization", "proxy-authorization", "x-api-key", "api-key", "cookie")


def _masked(head: str) -> str:
    """The review page hides credential header values (the capture file keeps the exact bytes)."""
    lines = []
    for line in head.split("\r\n"):
        name, sep, _ = line.partition(":")
        lines.append(f"{name}: (hidden on this page)" if sep and name.strip().lower() in _SECRET_HEADERS else line)
    return "\r\n".join(lines)


def _messages(es: list[dict[str, Any]], direction: str) -> list[tuple[float, float, str, bytes]]:
    """The HTTP/1 messages in one direction of a connection, in order: ``(first byte time, last byte time, head,
    body)``. A connection can carry several requests one after another (CODIE sends its background update, memory
    changes and the next conversation turn on one), so each gets its own card. The body is as sent (still chunked)."""
    parts = [(e["t"], e["data"].encode("latin-1")) for e in es if e["dir"] == direction]
    raw = b"".join(data for _, data in parts)
    ends, total = [], 0
    for t, data in parts:
        total += len(data)
        ends.append((total, t))

    def time_at(offset: int) -> float:
        return next((t for end_, t in ends if offset < end_), ends[-1][1] if ends else 0.0)

    out, pos = [], 0
    while pos < len(raw):
        head_end = raw.find(b"\r\n\r\n", pos)
        if head_end < 0:
            out.append((time_at(pos), time_at(len(raw) - 1), raw[pos:].decode("latin-1"), b""))
            break
        head = raw[pos:head_end].decode("latin-1")
        body_start = head_end + 4
        lower = head.lower()
        length = next((int(line.split(":", 1)[1]) for line in lower.split("\r\n")[1:]
                       if line.startswith("content-length:") and line.split(":", 1)[1].strip().isdigit()), None)
        if "chunked" in lower:
            body_end, scan = len(raw), body_start
            try:
                while True:
                    eol = raw.index(b"\r\n", scan)
                    size = int(raw[scan:eol].split(b";")[0], 16)
                    scan = eol + 2
                    if size == 0:
                        body_end = raw.index(b"\r\n\r\n", scan - 2) + 4 if raw[scan:scan + 2] != b"\r\n" else scan + 2
                        break
                    scan += size + 2
            except ValueError:
                body_end = len(raw)
        elif length is not None:
            body_end = min(len(raw), body_start + length)
        elif head.startswith("HTTP/") and not any(f" {code} " in head.split("\r\n")[0] + " " for code in ("204", "304")):
            body_end = len(raw)  # a reply without a length ends when the connection closes
        else:
            body_end = body_start
        out.append((time_at(pos), time_at(max(pos, body_end - 1)), head, raw[body_start:body_end]))
        pos = body_end
    return out


def _body(head: str, body: bytes) -> bytes:
    return _dechunk(body)[0] if "chunked" in head.lower() else body


def _json_or_empty(data: bytes) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def build_review(entries: list[dict[str, Any]], limit: int = 200) -> str:
    """One card per request: what was asked, what Open27 changed, the reply as CODIE got it, with timings."""
    esc = html.escape
    conns: dict[str, list[dict[str, Any]]] = collections.OrderedDict()
    for e in entries:
        conns.setdefault(e["conn"], []).append(e)
    exchanges = []
    for cid, es in conns.items():
        peer = es[0]["data"].replace("peer ", "") if es[0]["dir"] == "open" else "?"
        asked, sent = _messages(es, "from_codie"), _messages(es, "to_server")
        replies, received = _messages(es, "to_codie"), _messages(es, "from_server")
        closes = [e for e in es if e["dir"].endswith("eof")]
        for i, request in enumerate(asked):
            exchanges.append((cid, peer, i, len(asked), request, sent[i] if i < len(sent) else None,
                              replies[i] if i < len(replies) else None, received[i] if i < len(received) else None,
                              closes if i == len(asked) - 1 else []))
    items = exchanges[-limit:]
    cards, rows = [], []
    for cid, peer, i, count, request, sent_msg, reply, server_msg, closes in items:
        t0, _, req_head, req_raw = request
        req = _json_or_empty(_body(req_head, req_raw))
        sent = _json_or_empty(_body(sent_msg[2], sent_msg[3])) if sent_msg else {}
        resp_head, resp_body = (reply[2], reply[3]) if reply else ("", b"")
        identical = bool(reply and server_msg and server_msg[2] == reply[2] and server_msg[3] == reply[3])
        changed = {k: sent.get(k) for k in set(sent) | set(req) if k not in ("messages", "tools") and sent.get(k) != req.get(k)} if sent_msg else {}
        msgs = req.get("messages") or []
        last_user = next((m.get("content") for m in reversed(msgs) if isinstance(m, dict) and m.get("role") == "user"), "")
        if isinstance(last_user, list):
            last_user = " ".join(p.get("text", "") for p in last_user if isinstance(p, dict))
        forced = req.get("tool_choice") not in (None, "auto", "none")
        tool_names = [t.get("function", {}).get("name", "?") for t in req.get("tools") or [] if isinstance(t, dict)]
        kind = (f"memory ({tool_names[0]})" if len(tool_names) == 1 else "memory") if forced else "conversation"
        pieces, text, tool_calls, finish, chunked, complete = _reply(resp_head, resp_body)
        first = round(reply[0] - t0, 2) if reply else None
        done = round(reply[1] - t0, 2) if reply else None
        close_text = ", ".join(f"{e['dir']} +{e['t'] - t0:.2f}s" for e in closes)
        anchor = f"c{cid}-{i}"
        rows.append(f"<tr><td><a href='#{anchor}'>{_clock(t0)}</a></td><td>{esc(kind)}</td><td>{first}s / {done}s</td>"
                    f"<td>{esc(str(last_user)[:90])}</td><td>{esc(text[:110]) or ('tool call' if tool_calls else '')}</td></tr>")
        piece_html = "".join(f"<span class='pc'>{esc(p)}</span>" for p in pieces)
        messages_html = "".join(
            f"<div class='msg'><b>{esc(str(m.get('role')))}</b><pre>"
            f"{esc(m.get('content') if isinstance(m.get('content'), str) else json.dumps(m.get('content'), ensure_ascii=False))}</pre></div>"
            for m in msgs if isinstance(m, dict))
        top = {k: v for k, v in req.items() if k not in ("messages", "tools")}
        cards.append(f"""
<section id='{anchor}' class='card'>
<h2>{_clock(t0)} &middot; {esc(kind)}</h2>
<p class='meta'>connection {cid} from {esc(peer)}, request {i + 1} of {count} &middot; first reply byte +{first}s &middot; reply complete +{done}s
{f"&middot; closes: {esc(close_text)}" if close_text else ""}<br>
reply framing: {'chunked' if chunked else 'content-length'}, {'complete' if complete else 'INCOMPLETE'}, finish_reason={esc(str(finish))}
&middot; {'no reply recorded' if not reply else 'server side not recorded' if not server_msg else 'passed on unchanged, byte for byte' if identical else 'changed on the way back (speakable replies or repair)'}</p>
<h3>Last user message</h3><blockquote>{esc(str(last_user))}</blockquote>
<h3>Reply as CODIE received it</h3><blockquote>{esc(text) or '<em>(no text)</em>'}</blockquote>
{f"<p><b>Tool calls:</b> <code>{esc(json.dumps(tool_calls, ensure_ascii=False)[:2000])}</code></p>" if tool_calls else ""}
{"<p class='warn'><b>No tool call in this reply.</b> CODIE required one, so it will likely reject the reply and may ask again.</p>" if forced and reply and not tool_calls else ""}
<details><summary>Streamed pieces ({len(pieces)}), in order, text and tool calls</summary><div class='pcs'>{piece_html}</div></details>
<details><summary>What Open27 changed in the request</summary><pre>{esc(json.dumps(changed, ensure_ascii=False, indent=1))}</pre></details>
<details><summary>Request from CODIE: headers and fields ({len(msgs)} messages, {len(tool_names)} tools)</summary>
<pre>{esc(_masked(req_head))}</pre><pre>{esc(json.dumps(top, ensure_ascii=False, indent=1))}</pre><p>tools: {esc(", ".join(tool_names))}</p></details>
<details><summary>Request from CODIE: every message</summary>{messages_html}</details>
<details><summary>Reply headers and raw stream as sent to CODIE</summary><pre>{esc(resp_head)}</pre><pre>{esc(resp_body.decode('utf-8', 'replace'))}</pre></details>
</section>""")
    shown = f"the last {len(items)} of {len(exchanges)}" if len(exchanges) > len(items) else str(len(items))
    return f"""<!DOCTYPE html><html><head><meta charset='utf-8'><title>Open27 traffic capture</title>
<style>
body{{font:14px/1.45 system-ui,Segoe UI,sans-serif;margin:24px auto;max-width:1100px;color:#222;background:#fafafa}}
table{{border-collapse:collapse;width:100%;margin-bottom:24px;background:#fff}} td,th{{border-bottom:1px solid #ddd;padding:5px 8px;text-align:left;vertical-align:top}}
.card{{background:#fff;border:1px solid #ddd;border-left:6px solid #999;border-radius:6px;padding:12px 16px;margin:16px 0}}
h2{{font-size:16px;margin:0 0 6px}} h3{{font-size:13px;margin:12px 0 4px;color:#555}} .meta{{color:#666;font-size:12px}}
blockquote{{margin:0;padding:8px 12px;background:#f4f4f4;border-radius:4px;white-space:pre-wrap}}
pre{{white-space:pre-wrap;word-break:break-word;background:#f7f7f7;padding:8px;border-radius:4px;font-size:12px;max-height:500px;overflow:auto}}
.pc{{display:inline-block;border:1px solid #ccc;border-radius:3px;margin:2px;padding:0 3px;white-space:pre;font-family:Consolas,monospace;font-size:12px;background:#fff}}
details{{margin:6px 0}} summary{{cursor:pointer;color:#1a5fb4}} .warn{{background:#fff4e5;border-left:4px solid #e08a00;padding:6px 10px}}
</style></head><body>
<h1>Open27 traffic capture</h1>
<p>Built {datetime.datetime.now():%Y-%m-%d %H:%M:%S}. {shown} requests, newest last. Private: this page holds CODIE's prompt, chat history and replies.</p>
<table><tr><th>Time</th><th>Kind</th><th>First byte / done</th><th>Last user message</th><th>Reply</th></tr>{''.join(rows)}</table>
{''.join(cards)}
</body></html>"""
