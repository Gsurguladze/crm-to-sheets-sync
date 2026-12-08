"""Where rows go: a Google Sheet, or a local CSV file that behaves like one."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from urllib.parse import quote

from .httpx import error_message, parse_json
from .sheet_plan import Plan, apply_plan, col_letter

SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"


class SheetError(RuntimeError):
    pass


class CsvTarget:
    """A CSV file used as the 'sheet' in the offline demo and in tests."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.name = str(self.path)

    def read(self) -> list[list]:
        if not self.path.exists():
            return []
        with self.path.open(newline="", encoding="utf-8") as fh:
            return [row for row in csv.reader(fh)]

    def write(self, plan: Plan) -> None:
        if not plan.writes:
            return
        grid = apply_plan(self.read(), plan)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", newline="", encoding="utf-8") as fh:
            csv.writer(fh).writerows(grid)


class SheetsTarget:
    """One tab of a Google Sheet, through the Sheets API v4."""

    def __init__(self, spreadsheet_id: str, tab: str, token_source, transport):
        if not spreadsheet_id:
            raise SheetError("SHEET_ID is not set.")
        self.spreadsheet_id = spreadsheet_id
        self.tab = tab or "Deals"
        self.tokens = token_source
        self.transport = transport
        self.name = f"Google Sheet {spreadsheet_id[:6]}..., tab '{self.tab}'"
        self.requests = 0

    def _a1(self, rng: str) -> str:
        return "'" + self.tab.replace("'", "''") + "'!" + rng

    def _call(self, method: str, url: str, payload=None):
        headers = {"authorization": f"Bearer {self.tokens.token()}", "accept": "application/json"}
        body = None
        if payload is not None:
            headers["content-type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        status, _, resp = self.transport(method, url, headers, body)
        self.requests += 1
        return status, resp

    def _fail(self, status: int, resp: bytes, what: str):
        if status in (403, 404):
            raise SheetError(
                f"{what}: Google answered {status}. Share the spreadsheet with "
                f"{self.tokens.client_email} as Editor, and check SHEET_ID.")
        raise SheetError(f"{what}: Google answered {status}: {error_message(resp)}")

    def read(self) -> list[list]:
        url = (f"{SHEETS_API}/{self.spreadsheet_id}/values/{quote(self._a1('A1:ZZ'), safe='')}"
               "?valueRenderOption=FORMULA")
        status, resp = self._call("GET", url)
        if status == 400 and b"Unable to parse range" in resp:
            self._add_tab()
            return []
        if status != 200:
            self._fail(status, resp, "Reading the sheet failed")
        return (parse_json(resp) or {}).get("values", [])

    def _add_tab(self):
        url = f"{SHEETS_API}/{self.spreadsheet_id}:batchUpdate"
        payload = {"requests": [{"addSheet": {"properties": {
            "title": self.tab, "gridProperties": {"frozenRowCount": 1}}}}]}
        status, resp = self._call("POST", url, payload)
        if status != 200:
            self._fail(status, resp, f"Creating the tab '{self.tab}' failed")

    def write(self, plan: Plan) -> None:
        if not plan.writes:
            return
        data = []
        for row_idx, col_idx, cells in plan.writes:
            start = f"{col_letter(col_idx)}{row_idx + 1}"
            end = f"{col_letter(col_idx + len(cells) - 1)}{row_idx + 1}"
            data.append({"range": self._a1(f"{start}:{end}"), "values": [cells]})
        url = f"{SHEETS_API}/{self.spreadsheet_id}/values:batchUpdate"
        # USER_ENTERED so dates and numbers behave like typed values; text that could be read
        # as a formula was already prefixed with an apostrophe by the planner.
        status, resp = self._call("POST", url, {"valueInputOption": "USER_ENTERED", "data": data})
        if status != 200:
            self._fail(status, resp, "Writing to the sheet failed")
