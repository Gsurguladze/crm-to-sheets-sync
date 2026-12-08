"""Tiny HTTP layer on top of urllib.

Every network call in this project goes through a *transport*: a function
``transport(method, url, headers, body) -> (status, headers, body_bytes)``.
The real one is below; tests and the offline demo pass a fake one.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

USER_AGENT = "crm-to-sheets-sync/1.0 (+https://github.com/Gsurguladze/crm-to-sheets-sync)"


def urllib_transport(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
                     timeout: float = 30.0):
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("User-Agent", USER_AGENT)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in (err.headers or {}).items()}, err.read() or b""


def parse_json(body: bytes):
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def error_message(body: bytes, limit: int = 200) -> str:
    data = parse_json(body)
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)[:limit]
        if err:
            return str(err)[:limit]
    return body[:limit].decode("utf-8", "replace") if body else ""
