#!/usr/bin/env python3
"""boxboard - the family's shared notes, checklists and calendar on the Emergency Box.

One board for everyone on the box's Wi-Fi (no accounts). Kept in one JSON file inside My files
(BOARD_DIR, a hidden folder), so the admin page's backup to USB takes it along.

GET  /api/board/state[?since=REV]   everything, or {"rev": REV, "same": true} when nothing changed
POST /api/board/note        {"note": {...}, "base": UPDATED}   add (no id) or change a note
POST /api/board/note/delete {"id": ID}
POST /api/board/event       {"event": {...}, "base": UPDATED}  add (no id) or change an event
POST /api/board/event/delete {"id": ID}
A change based on an older copy ("base" is not the stored "updated") answers 409 with the
stored one, so two people editing the same note don't overwrite each other unseen.

Python standard library only. Listens on 127.0.0.1; nginx proxies /api/board/.
"""
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("BOXBOARD_HOST", "127.0.0.1")
PORT = int(os.environ.get("BOXBOARD_PORT", "8186"))
BOARD_DIR = os.environ.get("BOXBOARD_DIR", "/srv/box/myfiles/.board")
FILE = os.path.join(BOARD_DIR, "board.json")

MAX_NOTES, MAX_EVENTS, MAX_ITEMS = 1000, 5000, 300
MAX_TITLE, MAX_TEXT, MAX_ITEM = 200, 20000, 500
MAX_BODY = 256 * 1024
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
COLORS = ("", "green", "blue", "yellow", "red")
REPEATS = ("", "weekly", "monthly", "yearly")

_lock = threading.Lock()
_board = None
_seen = None      # the file's mtime when it was last read or written


class ApiError(Exception):
    def __init__(self, status, msg, extra=None):
        super().__init__(msg)
        self.status, self.msg, self.extra = status, msg, extra or {}


def _stamp():
    try:
        return os.stat(FILE).st_mtime_ns
    except OSError:
        return None


def load():
    """The board, read again whenever the file changed on disk (a restore from a USB backup)."""
    global _board, _seen
    if _board is None or _stamp() != _seen:
        _seen = _stamp()
        try:
            with open(FILE, encoding="utf-8") as f:
                b = json.load(f)
        except FileNotFoundError:
            b = {}
        except (OSError, ValueError) as e:
            # a damaged file is kept aside, never overwritten silently
            os.replace(FILE, FILE + ".damaged-%d" % time.time())
            sys.stderr.write("board.json unreadable (%s); kept as board.json.damaged-*\n" % e)
            b = {}
        _board = {"rev": int(b.get("rev", 0)), "notes": list(b.get("notes", [])), "events": list(b.get("events", []))}
    return _board


def save(b):
    global _seen
    b["rev"] += 1
    os.makedirs(BOARD_DIR, exist_ok=True)
    tmp = FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(b, f, ensure_ascii=False, separators=(",", ":"))
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, FILE)
    _seen = _stamp()


def text(v, limit, what):
    v = "" if v is None else str(v)
    if len(v) > limit:
        raise ApiError(400, "%s is too long (limit %d characters)." % (what, limit))
    return v


def clean_note(n):
    kind = n.get("kind") if n.get("kind") in ("note", "list") else "note"
    items = n.get("items") or []
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise ApiError(400, "A checklist holds up to %d items." % MAX_ITEMS)
    items = [{"t": text(i.get("t"), MAX_ITEM, "An item"), "done": bool(i.get("done"))}
             for i in items if isinstance(i, dict)]
    out = {"kind": kind, "title": text(n.get("title"), MAX_TITLE, "The title").strip(),
           "text": text(n.get("text"), MAX_TEXT, "The note") if kind == "note" else "",
           "items": items if kind == "list" else [],
           "color": n.get("color") if n.get("color") in COLORS else "",
           "pinned": bool(n.get("pinned"))}
    if not out["title"] and not out["text"].strip() and not any(i["t"].strip() for i in out["items"]):
        raise ApiError(400, "The note is empty.")
    return out


def clean_event(e):
    title = text(e.get("title"), MAX_TITLE, "The title").strip()
    if not title:
        raise ApiError(400, "Give the event a title.")
    date, end = e.get("date") or "", e.get("end") or ""
    if not DATE.match(date):
        raise ApiError(400, "Pick a date.")
    if end and (not DATE.match(end) or end < date):
        raise ApiError(400, "The end date is before the start.")
    start_t, end_t = e.get("time") or "", e.get("endTime") or ""
    if start_t and not TIME.match(start_t) or end_t and not TIME.match(end_t):
        raise ApiError(400, "Times are like 09:30.")
    if end_t and not start_t:
        end_t = ""
    return {"title": title, "date": date, "end": "" if end == date else end, "time": start_t, "endTime": end_t,
            "notes": text(e.get("notes"), MAX_TEXT, "The notes"),
            "repeat": e.get("repeat") if e.get("repeat") in REPEATS else ""}


def upsert(kind, obj, base):
    if not isinstance(obj, dict):
        raise ApiError(400, "Bad request.")
    key, limit, clean = ("notes", MAX_NOTES, clean_note) if kind == "note" else ("events", MAX_EVENTS, clean_event)
    new = clean(obj)
    with _lock:
        b = load()
        lst = b[key]
        oid = obj.get("id")
        now = time.time()
        if oid:
            cur = next((x for x in lst if x["id"] == oid), None)
            if cur is None:
                raise ApiError(404, "Someone deleted this in the meantime.")
            if base is not None and base != cur["updated"]:
                raise ApiError(409, "Someone changed this in the meantime.", {kind: cur})
            cur.update(new, updated=now)
            item = cur
        else:
            if len(lst) >= limit:
                raise ApiError(507, "The board is full (%d). Delete old ones first." % limit)
            item = {"id": secrets.token_hex(8), **new, "created": now, "updated": now}
            lst.append(item)
        save(b)
        return {kind: item, "rev": b["rev"]}


def delete(kind, oid):
    key = "notes" if kind == "note" else "events"
    with _lock:
        b = load()
        n = len(b[key])
        b[key] = [x for x in b[key] if x["id"] != oid]
        if len(b[key]) != n:
            save(b)
        return {"ok": True, "rev": b["rev"]}


class H(BaseHTTPRequestHandler):
    server_version = "boxboard"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p, _, q = self.path.partition("?")
        if p != "/api/board/state":
            return self.send(404, {"error": "No such action."})
        since = dict(x.partition("=")[::2] for x in q.split("&") if x).get("since")
        with _lock:
            b = load()
            if since and since == str(b["rev"]):
                return self.send(200, {"rev": b["rev"], "same": True})
            return self.send(200, b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            self.close_connection = True
            return self.send(413, {"error": "Too large."})
        raw = self.rfile.read(n) if n else b""
        try:
            # JSON only: a page from elsewhere can't send that without the browser asking first
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                raise ApiError(415, "JSON only.")
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                raise ApiError(400, "Bad request.")
            act = self.path.split("?")[0].rstrip("/")
            if act == "/api/board/note":
                r = upsert("note", body.get("note"), body.get("base"))
            elif act == "/api/board/event":
                r = upsert("event", body.get("event"), body.get("base"))
            elif act == "/api/board/note/delete":
                r = delete("note", body.get("id"))
            elif act == "/api/board/event/delete":
                r = delete("event", body.get("id"))
            else:
                raise ApiError(404, "No such action.")
            self.send(200, r)
        except ApiError as e:
            self.send(e.status, {"error": e.msg, **e.extra})
        except OSError as e:
            self.send(500, {"error": "Couldn't save: %s." % (e.strerror or e)})


def main():
    with _lock:
        load()
    srv = ThreadingHTTPServer((HOST, PORT), H)
    srv.daemon_threads = True
    sys.stderr.write("boxboard on %s:%d (%s)\n" % (HOST, PORT, FILE))
    srv.serve_forever()


if __name__ == "__main__":
    main()
