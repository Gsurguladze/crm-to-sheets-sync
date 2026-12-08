"""Pipedrive API v2 client: deals, deal fields and stages.

Follows Pipedrive's documented v2 conventions:
- base URL https://{companydomain}.pipedrive.com/api/v2, token in the ``x-api-token`` header
- cursor pagination: ``cursor`` + ``limit`` (max 500), next page in ``additional_data.next_cursor``
- incremental sync with ``updated_since`` (RFC 3339, no fractional seconds, inclusive)
- rate limits answer 429; we wait (``x-ratelimit-reset`` or exponential backoff) and retry
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from urllib.parse import urlencode

from .httpx import error_message, parse_json

PAGE_LIMIT = 500
# Token cost per request, from Pipedrive's rate-limiting docs (used for the usage summary).
TOKEN_COST = {"/deals": 10, "/dealFields": 10, "/stages": 5}


class PipedriveError(RuntimeError):
    pass


def rfc3339(value) -> str:
    """Format a datetime or ISO string as RFC 3339 in UTC without fractional seconds."""
    if isinstance(value, str):
        value = parse_time(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(text: str) -> datetime:
    text = text.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def retry_wait(headers: dict, attempt: int) -> float:
    for name in ("retry-after", "x-ratelimit-reset"):
        try:
            seconds = float(headers.get(name, ""))
        except ValueError:
            continue
        if seconds >= 0:
            return min(seconds + 0.5, 60.0)
    return float(min(2 ** attempt, 60))


class PipedriveClient:
    def __init__(self, company_domain: str, api_token: str, transport, sleep=time.sleep,
                 max_retries: int = 5):
        if not company_domain or not api_token:
            raise PipedriveError(
                "PIPEDRIVE_COMPANY_DOMAIN and PIPEDRIVE_API_TOKEN are needed. Add them to .env, "
                "or use --offline to run on the sample data.")
        domain = company_domain.replace("https://", "").split(".pipedrive.com")[0].strip("/")
        self.base = f"https://{domain}.pipedrive.com/api/v2"
        self._token = api_token
        self.transport = transport
        self.sleep = sleep
        self.max_retries = max_retries
        self.requests = 0
        self.tokens_used = 0
        self.retries = 0

    def _get(self, path: str, params: dict) -> dict:
        url = f"{self.base}{path}?{urlencode(params)}" if params else f"{self.base}{path}"
        headers = {"x-api-token": self._token, "accept": "application/json"}
        for attempt in range(self.max_retries + 1):
            status, resp_headers, body = self.transport("GET", url, headers, None)
            self.requests += 1
            self.tokens_used += TOKEN_COST.get(path, 10)
            if status == 429 or status >= 500:
                if attempt == self.max_retries:
                    raise PipedriveError(f"Pipedrive kept answering {status} after {attempt + 1} tries.")
                self.retries += 1
                self.sleep(retry_wait(resp_headers, attempt))
                continue
            if status == 401:
                raise PipedriveError("Pipedrive rejected the API token (401). Check PIPEDRIVE_API_TOKEN.")
            if status >= 400:
                raise PipedriveError(f"Pipedrive {path} answered {status}: {error_message(body)}")
            data = parse_json(body)
            if not isinstance(data, dict) or data.get("success") is False:
                raise PipedriveError(f"Pipedrive {path} returned an unexpected response.")
            return data
        raise PipedriveError("unreachable")

    def paginate(self, path: str, params: dict | None = None):
        cursor = None
        while True:
            query = dict(params or {}, limit=PAGE_LIMIT)
            if cursor:
                query["cursor"] = cursor
            data = self._get(path, query)
            yield from data.get("data") or []
            cursor = (data.get("additional_data") or {}).get("next_cursor")
            if not cursor:
                return

    def deals(self, updated_since=None):
        params = {"sort_by": "update_time", "sort_direction": "asc"}
        if updated_since:
            params["updated_since"] = rfc3339(updated_since)
        return self.paginate("/deals", params)

    def deal_fields(self):
        return list(self.paginate("/dealFields"))

    def stages(self):
        return list(self.paginate("/stages"))
