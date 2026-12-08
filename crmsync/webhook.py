"""Real-time updates: a small HTTP endpoint for Pipedrive webhooks (version 2.0).

Pipedrive sends ``{"meta": {...}, "data": {...}, "previous": {...}}``. ``meta.action`` is
create / change / delete, ``meta.entity`` is the object type, ``meta.id`` is the event ID.

Design choices:
- HTTP Basic auth (set ``http_auth_user`` / ``http_auth_password`` when you create the
  webhook in Pipedrive), compared in constant time.
- Answer 200 straight away and do the sheet work on a single worker thread. Pipedrive
  counts anything slower than 10 seconds as a failure and retries (after 3, 30, 150 s).
- Retries can deliver the same event twice, so events are de-duplicated by ``meta.id``.
- A deleted deal keeps its row; its Status becomes "deleted".
"""

from __future__ import annotations

import base64
import hmac
import json
import queue
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .sync import mark_deleted, write_deals

MAX_BODY = 1_000_000


class EventProcessor:
    def __init__(self, target, catalog, log=print, remember: int = 5000):
        self.target = target
        self.catalog = catalog
        self.log = log
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.remember = remember
        self.lock = threading.Lock()
        self.counts = {"applied": 0, "duplicate": 0, "ignored": 0}

    def handle(self, payload: dict) -> str:
        meta = payload.get("meta") or {}
        event_id = str(meta.get("id") or "")
        with self.lock:
            if event_id and event_id in self.seen:
                self.counts["duplicate"] += 1
                return f"duplicate event {event_id[:8]} ignored"
            if event_id:
                self.seen[event_id] = None
                while len(self.seen) > self.remember:
                    self.seen.popitem(last=False)
            entity, action = meta.get("entity"), meta.get("action")
            if str(meta.get("version", "2.0")) != "2.0" or entity != "deal":
                self.counts["ignored"] += 1
                return f"ignored ({entity or '?'} / version {meta.get('version', '?')})"
            deal_id = meta.get("entity_id") or (payload.get("data") or {}).get("id")
            if action == "delete" or payload.get("data") is None:
                plan = mark_deleted(self.target, deal_id)
                self.counts["applied"] += 1
                return f"deal {deal_id} deleted -> " + ("row marked 'deleted'" if plan.updated else "not in sheet")
            if action in ("create", "change"):
                plan = write_deals(self.target, self.catalog, [payload["data"]])
                self.counts["applied"] += 1
                what = "added" if plan.inserted else ("updated" if plan.updated else "already up to date")
                changed = ", ".join(sorted((payload.get("previous") or {}).keys()))
                return f"deal {deal_id} {action} -> row {what}" + (f" ({changed})" if changed else "")
            self.counts["ignored"] += 1
            return f"ignored action {action!r}"


def basic_auth_ok(header: str | None, user: str, password: str) -> bool:
    if not header or not header.startswith("Basic "):
        return False
    try:
        given = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    expected = f"{user}:{password}"
    return hmac.compare_digest(given.encode(), expected.encode())


def make_server(processor: EventProcessor, user: str, password: str, host: str = "127.0.0.1",
                port: int = 8787, path: str = "/pipedrive", log=print):
    if not user or not password:
        raise ValueError("WEBHOOK_USER and WEBHOOK_PASSWORD must be set: the endpoint never runs without auth.")
    work: "queue.Queue[dict | None]" = queue.Queue()

    def worker():
        while True:
            item = work.get()
            if item is None:
                return
            try:
                log("  webhook: " + processor.handle(item))
            except Exception as err:  # keep the worker alive; Pipedrive already got its 200
                log(f"  webhook: failed ({type(err).__name__}: {err})")
            finally:
                work.task_done()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, obj: dict, extra: dict | None = None):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.path.split("?")[0] != path:
                return self._reply(404, {"ok": False})
            if not basic_auth_ok(self.headers.get("authorization"), user, password):
                log("  webhook: rejected a request with wrong credentials (401)")
                return self._reply(401, {"ok": False}, {"www-authenticate": 'Basic realm="crmsync"'})
            length = int(self.headers.get("content-length") or 0)
            if length <= 0 or length > MAX_BODY:
                return self._reply(413 if length > MAX_BODY else 400, {"ok": False})
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return self._reply(400, {"ok": False, "error": "invalid JSON"})
            if not isinstance(payload, dict):
                return self._reply(400, {"ok": False})
            work.put(payload)
            self._reply(200, {"ok": True})

        def do_GET(self):
            if self.path == "/health":
                return self._reply(200, {"ok": True})
            return self._reply(404, {"ok": False})

        def log_message(self, *args):  # keep the console readable
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    server.work_queue = work  # type: ignore[attr-defined]

    def stop():
        server.shutdown()
        server.server_close()
        work.put(None)
        thread.join(timeout=5)

    server.stop = stop  # type: ignore[attr-defined]
    return server
