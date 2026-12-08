"""Scheduled sync (full or incremental) and the shared row writer used by webhooks."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .pipedrive import parse_time, rfc3339
from .sheet_plan import plan_status, plan_upsert
from .transform import STATUS_COLUMN, FieldMap, columns_for, deal_to_row


class State:
    """Remembers the newest deal update_time already synced (for incremental runs)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    @property
    def last_update_time(self):
        return self.data.get("last_update_time")

    def save(self, last_update_time, now: datetime):
        self.data = {"last_update_time": last_update_time, "last_run": rfc3339(now)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")


class Catalog:
    """Field names and stage names, loaded once and refreshed when something unknown shows up."""

    def __init__(self, client, custom_fields=None):
        self.client = client
        self.custom_fields = custom_fields
        self._tried: set = set()
        self.refresh()

    def refresh(self):
        self.field_map = FieldMap(self.client.deal_fields())
        self.stages = {s.get("id"): s.get("name", "") for s in self.client.stages()}
        self.columns = columns_for(self.field_map, self.custom_fields)

    def ensure_known(self, deal: dict):
        unknown = set()
        if deal.get("stage_id") and deal.get("stage_id") not in self.stages:
            unknown.add(f"stage:{deal['stage_id']}")
        unknown |= {f"field:{k}" for k in (deal.get("custom_fields") or {}) if k not in self.field_map.by_key}
        unknown -= self._tried
        if unknown:
            self._tried |= unknown  # refresh once per unknown id, not once per deal
            self.refresh()


@dataclass
class SyncResult:
    mode: str
    since: str | None
    fetched: int
    inserted: int
    updated: int
    unchanged: int
    newest: str | None


def write_deals(target, catalog: Catalog, deals: list[dict], now=None):
    now = now or datetime.now(timezone.utc)
    for d in deals:
        catalog.ensure_known(d)
    rows = [deal_to_row(d, catalog.field_map, catalog.stages, catalog.columns, now) for d in deals]
    plan = plan_upsert(target.read(), catalog.columns, rows)
    target.write(plan)
    return plan


def mark_deleted(target, deal_id):
    plan = plan_status(target.read(), deal_id, STATUS_COLUMN, "deleted")
    target.write(plan)
    return plan


def run_sync(client, target, state: State, catalog: Catalog, full: bool = False, now=None) -> SyncResult:
    now = now or datetime.now(timezone.utc)
    since = None if full else state.last_update_time
    deals = list(client.deals(updated_since=since))
    plan = write_deals(target, catalog, deals, now) if deals else None
    newest = since
    for d in deals:
        if d.get("update_time") and (newest is None or parse_time(d["update_time"]) > parse_time(newest)):
            newest = rfc3339(d["update_time"])
    state.save(newest, now)
    return SyncResult(
        mode="full" if since is None else "incremental",
        since=since,
        fetched=len(deals),
        inserted=plan.inserted if plan else 0,
        updated=plan.updated if plan else 0,
        unchanged=plan.unchanged if plan else 0,
        newest=newest,
    )
