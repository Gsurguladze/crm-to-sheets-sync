"""Turn a Pipedrive deal into one spreadsheet row.

Custom fields arrive keyed by a 40-character hash. ``FieldMap`` turns those hashes into
the names people see in Pipedrive, and option IDs (single/multiple options) into labels.
It accepts both the v2 field metadata names (``field_code``/``field_name``) and the v1
names (``key``/``name``).
"""

from __future__ import annotations

from datetime import datetime, timezone

KEY_COLUMN = "Deal ID"
STATUS_COLUMN = "Status"

BASE_COLUMNS = [
    ("Deal ID", "id"),
    ("Title", "title"),
    ("Status", "status"),
    ("Stage", None),
    ("Value", "value"),
    ("Currency", "currency"),
    ("Owner ID", "owner_id"),
    ("Expected close", "expected_close_date"),
    ("Created", "add_time"),
    ("Updated", "update_time"),
    ("Won", "won_time"),
    ("Lost", "lost_time"),
]
SYNCED_COLUMN = "Synced at"


class FieldMap:
    def __init__(self, fields: list[dict]):
        self.by_key: dict[str, dict] = {}
        for f in fields or []:
            key = f.get("field_code") or f.get("key")
            if not key:
                continue
            options = {}
            for opt in f.get("options") or []:
                if isinstance(opt, dict) and "id" in opt:
                    options[str(opt["id"])] = opt.get("label", str(opt["id"]))
            self.by_key[key] = {
                "name": f.get("field_name") or f.get("name") or key,
                "type": f.get("field_type") or "",
                "options": options,
                "custom": bool(f.get("is_custom_field", len(key) == 40)),
            }

    def custom_names(self) -> list[str]:
        return [v["name"] for v in self.by_key.values() if v["custom"]]

    def decode(self, key: str, value):
        meta = self.by_key.get(key)
        if value is None or value == "":
            return ""
        if meta is None:
            return _plain(value)
        ftype = meta["type"]
        if ftype == "enum":
            return meta["options"].get(str(value), str(value))
        if ftype == "set":
            items = value if isinstance(value, list) else str(value).split(",")
            return ", ".join(meta["options"].get(str(i).strip(), str(i).strip()) for i in items if str(i).strip())
        if ftype == "monetary" and isinstance(value, dict):
            amount, currency = value.get("value"), value.get("currency") or ""
            return f"{_plain(amount)} {currency}".strip() if amount is not None else ""
        return _plain(value)


def _plain(value):
    if isinstance(value, dict):
        for k in ("value", "name", "label"):
            if k in value:
                return _plain(value[k])
        return str(value)
    if isinstance(value, list):
        return ", ".join(str(_plain(v)) for v in value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def columns_for(field_map: FieldMap, custom_fields: list[str] | None = None) -> list[str]:
    custom = custom_fields if custom_fields is not None else sorted(field_map.custom_names())
    return [name for name, _ in BASE_COLUMNS] + list(custom) + [SYNCED_COLUMN]


def deal_to_row(deal: dict, field_map: FieldMap, stages: dict, columns: list[str],
                now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    row = {}
    for name, src in BASE_COLUMNS:
        if name == "Stage":
            stage_id = deal.get("stage_id")
            row[name] = stages.get(stage_id, stages.get(str(stage_id), f"stage {stage_id}" if stage_id else ""))
        elif deal.get("is_deleted") and name == STATUS_COLUMN:
            row[name] = "deleted"
        else:
            row[name] = _plain(deal.get(src)) if deal.get(src) is not None else ""
    wanted = set(columns)
    for key, value in (deal.get("custom_fields") or {}).items():
        meta = field_map.by_key.get(key)
        name = meta["name"] if meta else key
        if name in wanted:
            row[name] = field_map.decode(key, value)
    row[SYNCED_COLUMN] = now.replace(microsecond=0).strftime("%Y-%m-%d %H:%M:%S UTC")
    return {c: row.get(c, "") for c in columns}
