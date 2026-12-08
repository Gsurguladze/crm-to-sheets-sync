"""An offline stand-in for the Pipedrive API, serving the fictional data in fixtures/.

It answers the same URLs the real client calls and honours ``updated_since``,
``sort_by=update_time``, ``limit`` and ``cursor``, so the offline demo and the tests run
the real client code, pagination and retry logic included.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .env import ROOT
from .pipedrive import parse_time

FIXTURES = ROOT / "fixtures"


def load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakePipedrive:
    def __init__(self, page_size: int = 3, rate_limit_once: bool = False, fixtures: Path = FIXTURES):
        self.deals = {d["id"]: d for d in json.loads((fixtures / "deals.json").read_text(encoding="utf-8"))}
        self.fields = json.loads((fixtures / "deal_fields.json").read_text(encoding="utf-8"))
        self.stage_list = json.loads((fixtures / "stages.json").read_text(encoding="utf-8"))
        self.page_size = page_size
        self.rate_limit_once = rate_limit_once
        self.calls: list[str] = []

    def apply_edits(self, deals: list[dict]):
        for d in deals:
            self.deals[d["id"]] = d

    def _page(self, items: list, query: dict) -> dict:
        limit = min(int(query.get("limit", ["100"])[0]), 500, self.page_size)
        start = int(base64.b64decode(query["cursor"][0]).decode()) if "cursor" in query else 0
        page = items[start:start + limit]
        nxt = start + limit
        cursor = base64.b64encode(str(nxt).encode()).decode() if nxt < len(items) else None
        return {"success": True, "data": page, "additional_data": {"next_cursor": cursor}}

    def __call__(self, method, url, headers=None, body=None):
        parsed = urlparse(url)
        self.calls.append(f"{method} {parsed.path}?{parsed.query}")
        if not (headers or {}).get("x-api-token"):
            return 401, {}, b'{"success":false,"error":"unauthorized access"}'
        if self.rate_limit_once and parsed.path.endswith("/deals"):
            self.rate_limit_once = False
            return 429, {"x-ratelimit-reset": "1", "x-ratelimit-remaining": "0"}, b'{"success":false}'
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/api/v2/deals"):
            items = [d for d in self.deals.values() if not d.get("is_deleted")]
            if "updated_since" in query:
                since = parse_time(query["updated_since"][0])
                items = [d for d in items if parse_time(d["update_time"]) >= since]
            items.sort(key=lambda d: (d["update_time"], d["id"]))
            payload = self._page(items, query)
        elif parsed.path.endswith("/api/v2/dealFields"):
            payload = self._page(self.fields, query)
        elif parsed.path.endswith("/api/v2/stages"):
            payload = self._page(self.stage_list, query)
        else:
            return 404, {}, b'{"success":false,"error":"not found"}'
        return 200, {"x-ratelimit-remaining": "39"}, json.dumps(payload).encode()
