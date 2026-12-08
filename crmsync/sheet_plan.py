"""Work out which cells to write so the sheet matches the CRM, without duplicates.

The plan is pure (no I/O), so the same logic drives Google Sheets and the local CSV
"sheet" used by the offline demo.

Rules:
- Row 1 is the header. Rows are matched on the "Deal ID" column (upsert).
- Only the columns this tool manages are written. Columns someone added by hand
  (notes, formulas, follow-up dates) are never touched.
- New managed columns are added to the right of the existing header.
- Text that starts with = + - @ is written as plain text, so a deal title can never
  become a spreadsheet formula (formula injection).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .transform import KEY_COLUMN

FORMULA_PREFIXES = ("=", "+", "-", "@")


@dataclass
class Plan:
    writes: list = field(default_factory=list)   # (row_index, col_index, [values]) 0-based
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0


def safe_cell(value):
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def _norm(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if text.startswith("'") and text[1:2] in FORMULA_PREFIXES:
        text = text[1:]
    if text.endswith(".0") and text[:-2].lstrip("-").isdigit():
        text = text[:-2]
    return text


def _segments(positions: list[int]):
    """Split sorted column positions into runs of consecutive columns."""
    runs, start, prev = [], None, None
    for p in positions:
        if start is None:
            start = prev = p
        elif p == prev + 1:
            prev = p
        else:
            runs.append((start, prev))
            start = prev = p
    if start is not None:
        runs.append((start, prev))
    return runs


def plan_upsert(values: list[list], columns: list[str], rows: list[dict]) -> Plan:
    plan = Plan()
    header = list(values[0]) if values else []
    header = [str(h) for h in header]
    while header and header[-1] == "":
        header.pop()
    pos = {}
    new_headers = []
    for col in columns:
        if col in header:
            pos[col] = header.index(col)
        else:
            pos[col] = len(header) + len(new_headers)
            new_headers.append(col)
    if new_headers:
        plan.writes.append((0, len(header), list(new_headers)))

    key_pos = pos[KEY_COLUMN]
    existing = {}
    last_row = 0
    for i, row in enumerate(values[1:], start=1):
        if any(str(c).strip() for c in row):
            last_row = i
        key = _norm(row[key_pos]) if key_pos < len(row) else ""
        if key:
            existing[key] = i

    latest = {}
    for r in rows:
        latest[_norm(r.get(KEY_COLUMN))] = r
    ordered_positions = sorted(pos[c] for c in columns)
    runs = _segments(ordered_positions)
    by_pos = {pos[c]: c for c in columns}
    next_row = last_row + 1

    for key, r in latest.items():
        if not key:
            continue
        if key in existing:
            idx = existing[key]
            current = values[idx]
            same = all(
                _norm(current[pos[c]] if pos[c] < len(current) else "") == _norm(r.get(c, ""))
                for c in columns if c != "Synced at")
            if same:
                plan.unchanged += 1
                continue
            plan.updated += 1
        else:
            idx = next_row
            next_row += 1
            plan.inserted += 1
        for start, end in runs:
            plan.writes.append((idx, start, [safe_cell(r.get(by_pos[p], "")) for p in range(start, end + 1)]))
    return plan


def plan_status(values: list[list], deal_id, status_column: str, status: str) -> Plan:
    plan = Plan()
    if not values:
        return plan
    header = [str(h) for h in values[0]]
    if KEY_COLUMN not in header or status_column not in header:
        return plan
    kp, sp = header.index(KEY_COLUMN), header.index(status_column)
    for i, row in enumerate(values[1:], start=1):
        if kp < len(row) and _norm(row[kp]) == _norm(deal_id):
            plan.writes.append((i, sp, [status]))
            plan.updated = 1
            return plan
    return plan


def apply_plan(values: list[list], plan: Plan) -> list[list]:
    """Apply writes to an in-memory grid (used by the CSV target and tests)."""
    grid = [list(r) for r in values]
    for row_idx, col_idx, cells in plan.writes:
        while len(grid) <= row_idx:
            grid.append([])
        row = grid[row_idx]
        need = col_idx + len(cells)
        if len(row) < need:
            row.extend([""] * (need - len(row)))
        for j, v in enumerate(cells):
            # Keep the leading apostrophe: a CSV opened in Excel would otherwise run "=..." as a formula.
            row[col_idx + j] = v
    width = max((len(r) for r in grid), default=0)
    return [r + [""] * (width - len(r)) for r in grid]


def col_letter(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    s, n = "", index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s
