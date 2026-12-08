"""Command line: sync, serve (webhooks), replay, demo."""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
import urllib.request
from pathlib import Path

from .env import ROOT, load_settings
from .fake_pipedrive import FakePipedrive, load
from .google_auth import GoogleAuthError, TokenSource, load_service_account
from .httpx import urllib_transport
from .pipedrive import PipedriveClient, PipedriveError
from .sync import Catalog, State, run_sync
from .targets import CsvTarget, SheetError, SheetsTarget
from .webhook import EventProcessor, make_server

OUTPUT = ROOT / "output"


def build(settings: dict, offline: bool, csv_path: str | None, sleep=time.sleep):
    transport = FakePipedrive() if offline else urllib_transport
    client = PipedriveClient(
        settings.get("PIPEDRIVE_COMPANY_DOMAIN") or ("demo-agency" if offline else ""),
        settings.get("PIPEDRIVE_API_TOKEN") or ("offline-demo" if offline else ""),
        transport, sleep=sleep)
    if csv_path or offline or not settings.get("SHEET_ID"):
        target = CsvTarget(Path(csv_path) if csv_path else OUTPUT / "deals.csv")
    else:
        sa = load_service_account(settings.get("GOOGLE_SERVICE_ACCOUNT_FILE", ""))
        target = SheetsTarget(settings["SHEET_ID"], settings.get("SHEET_TAB") or "Deals",
                              TokenSource(sa, urllib_transport), urllib_transport)
    custom = settings.get("SYNC_CUSTOM_FIELDS")
    custom_fields = [c.strip() for c in custom.split(",") if c.strip()] if custom else None
    return client, target, custom_fields


def cmd_sync(args, settings):
    client, target, custom = build(settings, args.offline, args.csv)
    state = State(Path(args.state) if args.state else OUTPUT / "state.json")
    catalog = Catalog(client, custom)
    res = run_sync(client, target, state, catalog, full=args.full)
    since = f" since {res.since}" if res.since else ""
    print(f"{res.mode.capitalize()} sync{since}: {res.fetched} deal(s) from Pipedrive -> {target.name}")
    print(f"  {res.inserted} added, {res.updated} updated, {res.unchanged} unchanged")
    print(f"  Pipedrive: {client.requests} request(s), about {client.tokens_used} API tokens"
          + (f", {client.retries} retry after rate limit" if client.retries else ""))


def cmd_serve(args, settings):
    client, target, custom = build(settings, args.offline, args.csv)
    catalog = Catalog(client, custom)
    user, password = settings.get("WEBHOOK_USER", ""), settings.get("WEBHOOK_PASSWORD", "")
    server = make_server(EventProcessor(target, catalog), user, password, args.host, args.port)
    print(f"Listening on http://{args.host}:{server.server_address[1]}/pipedrive -> {target.name}")
    print("Put a tunnel or reverse proxy with HTTPS in front of it before giving the URL to Pipedrive.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.stop()


def cmd_replay(args, settings):
    client, target, custom = build(settings, args.offline, args.csv)
    processor = EventProcessor(target, Catalog(client, custom))
    for f in args.files:
        print(f"{Path(f).name}: {processor.handle(json.loads(Path(f).read_text(encoding='utf-8')))}")


def post(url: str, payload: dict, user: str, password: str):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"content-type": "application/json",
                                          "authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as err:
        return err.code


def cmd_demo(args, settings):
    """Offline walkthrough on fictional data: full sync, incremental sync, live webhooks."""
    out = Path(args.out)
    sheet = CsvTarget(out / "demo-sheet.csv")
    for p in (sheet.path, out / "demo-state.json"):
        if p.exists():
            p.unlink()
    fake = FakePipedrive(page_size=3, rate_limit_once=True)
    waits = []
    client = PipedriveClient("demo-agency", "offline-demo", fake, sleep=lambda s: (waits.append(s), time.sleep(min(s, 1.5))))
    state = State(out / "demo-state.json")
    catalog = Catalog(client)
    print("Offline demo on fictional data (no network, no API keys)\n")

    print("1) First run: full sync")
    res = run_sync(client, sheet, state, catalog, full=True)
    print(f"   {res.fetched} deals read in pages of 3 (cursor pagination); "
          f"rate-limited once (429), waited {waits[0]:.1f}s and retried")
    print(f"   sheet: {res.inserted} rows added")

    print("\n2) A salesperson adds their own 'Notes' column in the sheet")
    grid = sheet.read()
    grid[0].append("Notes")
    for row in grid[1:]:
        row.append("Called twice, very keen" if row[0] == "103" else "")
    sheet.path.write_text("", encoding="utf-8")
    import csv
    with sheet.path.open("w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows(grid)
    print("   Notes for deal 103: 'Called twice, very keen'")

    print("\n3) Someone edits deal 105 in Pipedrive; the scheduled sync runs again")
    fake.apply_edits(load("deals_later_edits.json"))
    res = run_sync(client, sheet, state, catalog)
    print(f"   incremental sync since {res.since}: {res.fetched} deal(s) returned "
          f"-> {res.updated} updated, {res.unchanged} unchanged, 0 duplicates")

    print("\n4) Real-time webhooks to a local endpoint (HTTP Basic auth)")
    user, password = "demo-hook", "demo-password-only-for-offline-run"
    messages: list[str] = []
    server = make_server(EventProcessor(sheet, catalog, log=messages.append), user, password,
                         port=0, log=lambda m: messages.append(m.strip().replace("webhook: ", "")))
    url = f"http://127.0.0.1:{server.server_address[1]}/pipedrive"
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    hooks = sorted((ROOT / "fixtures" / "webhooks").glob("*.json"))
    for f in hooks:
        status = post(url, json.loads(f.read_text(encoding="utf-8")), user, password)
        server.work_queue.join()
        print(f"   POST {f.name} -> HTTP {status}")
        for m in messages:
            print("      " + m)
        messages.clear()
    status = post(url, {"meta": {"id": "x"}}, user, "wrong-password")
    print(f"   POST with a wrong password -> HTTP {status}, nothing written")
    server.stop()

    rows = sheet.read()
    header = rows[0]
    print(f"\nDone. {len(rows) - 1} rows in {sheet.path.relative_to(ROOT) if sheet.path.is_relative_to(ROOT) else sheet.path}")
    pick = ["Deal ID", "Title", "Status", "Stage", "Value", "Notes"]
    idx = [header.index(c) for c in pick]
    print("   " + " | ".join(pick))
    for r in rows[1:]:
        print("   " + " | ".join(str(r[i]) if i < len(r) else "" for i in idx))
    print("\n   Deal 108's title starts with '-', so it is saved as text (leading apostrophe) "
          "and can never run as a formula.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="crmsync", description="Sync Pipedrive deals into Google Sheets.")
    sub = p.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--offline", action="store_true", help="use the fictional sample data, no network")
    common.add_argument("--csv", help="write to this CSV file instead of Google Sheets")
    s = sub.add_parser("sync", parents=[common], help="full or incremental sync (run it on a schedule)")
    s.add_argument("--full", action="store_true", help="ignore the saved state and sync every deal")
    s.add_argument("--state", help="state file (default output/state.json)")
    w = sub.add_parser("serve", parents=[common], help="receive Pipedrive webhooks")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8787)
    r = sub.add_parser("replay", parents=[common], help="feed saved webhook JSON files through the handler")
    r.add_argument("files", nargs="+")
    d = sub.add_parser("demo", help="offline walkthrough on fictional data")
    d.add_argument("--out", default=str(OUTPUT))
    args = p.parse_args(argv)
    settings = load_settings()
    try:
        {"sync": cmd_sync, "serve": cmd_serve, "replay": cmd_replay, "demo": cmd_demo}[args.cmd](args, settings)
    except (PipedriveError, SheetError, GoogleAuthError, ValueError) as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    return 0
