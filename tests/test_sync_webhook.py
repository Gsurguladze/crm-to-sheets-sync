import base64
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from crmsync.env import ROOT, parse_env
from crmsync.fake_pipedrive import FakePipedrive, load
from crmsync.pipedrive import PipedriveClient
from crmsync.sync import Catalog, State, run_sync
from crmsync.targets import CsvTarget
from crmsync.webhook import EventProcessor, basic_auth_ok, make_server

HOOKS = ROOT / "fixtures" / "webhooks"


def hook(name):
    return json.loads((HOOKS / name).read_text(encoding="utf-8"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.fake = FakePipedrive()
        self.client = PipedriveClient("demo", "tok", self.fake, sleep=lambda s: None)
        self.sheet = CsvTarget(self.dir / "sheet.csv")
        self.state = State(self.dir / "state.json")
        self.catalog = Catalog(self.client)

    def tearDown(self):
        self.tmp.cleanup()

    def ids(self):
        return [r[0] for r in self.sheet.read()[1:]]

    def cell(self, deal_id, column):
        rows = self.sheet.read()
        i = rows[0].index(column)
        return next(r[i] for r in rows[1:] if r[0] == str(deal_id))


class SyncTest(Base):
    def test_full_then_incremental(self):
        first = run_sync(self.client, self.sheet, self.state, self.catalog, full=True)
        self.assertEqual((first.mode, first.fetched, first.inserted), ("full", 7, 7))
        self.assertEqual(self.state.last_update_time, "2026-12-06T17:30:00Z")

        nothing = run_sync(self.client, self.sheet, self.state, self.catalog)
        self.assertEqual((nothing.mode, nothing.inserted, nothing.updated), ("incremental", 0, 0))

        self.fake.apply_edits(load("deals_later_edits.json"))
        later = run_sync(self.client, self.sheet, self.state, self.catalog)
        self.assertEqual((later.updated, later.inserted), (1, 0))
        self.assertEqual(self.cell(105, "Value"), "7400")
        self.assertEqual(self.ids(), [str(i) for i in range(101, 108)])
        self.assertIn("updated_since=2026-12-06T17%3A30%3A00Z", self.fake.calls[-1])

    def test_state_survives_a_restart(self):
        run_sync(self.client, self.sheet, self.state, self.catalog, full=True)
        self.assertEqual(State(self.dir / "state.json").last_update_time, "2026-12-06T17:30:00Z")


class WebhookProcessorTest(Base):
    def setUp(self):
        super().setUp()
        run_sync(self.client, self.sheet, self.state, self.catalog, full=True)
        self.p = EventProcessor(self.sheet, self.catalog, log=lambda m: None)

    def test_change_create_retry_delete(self):
        self.assertIn("row updated", self.p.handle(hook("01-deal-won.json")))
        self.assertEqual(self.cell(103, "Status"), "won")
        self.assertIn("row added", self.p.handle(hook("02-new-deal.json")))
        self.assertEqual(self.cell(108, "Title"), "'-15% spring promo landing page")
        self.assertIn("duplicate", self.p.handle(hook("03-retry-of-01.json")))
        self.assertIn("marked 'deleted'", self.p.handle(hook("04-deal-deleted.json")))
        self.assertEqual(self.cell(104, "Status"), "deleted")
        self.assertEqual(self.p.counts, {"applied": 3, "duplicate": 1, "ignored": 0})
        self.assertEqual(len(self.ids()), 8)

    def test_other_entities_and_versions_are_ignored(self):
        ev = hook("01-deal-won.json")
        ev["meta"].update(entity="person", id="other-1")
        self.assertIn("ignored", self.p.handle(ev))
        ev["meta"].update(entity="deal", version="1.0", id="other-2")
        self.assertIn("ignored", self.p.handle(ev))

    def test_new_custom_field_triggers_one_refresh(self):
        ev = hook("02-new-deal.json")
        ev["data"]["custom_fields"]["f" * 40] = "x"
        n = len(self.fake.calls)
        self.p.handle(ev)
        ev2 = hook("02-new-deal.json")
        ev2["meta"]["id"] = "another"
        ev2["data"]["custom_fields"]["f" * 40] = "y"
        self.p.handle(ev2)
        refreshes = [c for c in self.fake.calls[n:] if "dealFields" in c and "cursor=" not in c]
        self.assertEqual(len(refreshes), 1)


class WebhookServerTest(Base):
    def post(self, url, payload, user="u", password="p", raw=None):
        data = raw if raw is not None else json.dumps(payload).encode()
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "content-type": "application/json",
            "authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as err:
            return err.code

    def test_end_to_end(self):
        run_sync(self.client, self.sheet, self.state, self.catalog, full=True)
        server = make_server(EventProcessor(self.sheet, self.catalog, log=lambda m: None), "u", "p",
                             port=0, log=lambda m: None)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            self.assertEqual(self.post(base + "/pipedrive", hook("02-new-deal.json")), 200)
            server.work_queue.join()
            self.assertIn("108", self.ids())
            self.assertEqual(self.post(base + "/pipedrive", hook("01-deal-won.json"), password="nope"), 401)
            self.assertEqual(self.post(base + "/pipedrive", None, raw=b"{not json"), 400)
            self.assertEqual(self.post(base + "/elsewhere", {}), 404)
            server.work_queue.join()
            self.assertEqual(self.cell(103, "Status"), "open")  # the rejected event changed nothing
        finally:
            server.stop()

    def test_refuses_to_run_without_auth(self):
        with self.assertRaises(ValueError):
            make_server(EventProcessor(self.sheet, self.catalog), "", "", port=0)

    def test_basic_auth(self):
        good = "Basic " + base64.b64encode(b"u:p").decode()
        self.assertTrue(basic_auth_ok(good, "u", "p"))
        self.assertFalse(basic_auth_ok(good, "u", "q"))
        self.assertFalse(basic_auth_ok("Bearer x", "u", "p"))
        self.assertFalse(basic_auth_ok("Basic !!!", "u", "p"))
        self.assertFalse(basic_auth_ok(None, "u", "p"))


class EnvTest(unittest.TestCase):
    def test_parse_env(self):
        env = parse_env('# c\nPIPEDRIVE_API_TOKEN="abc"\nSHEET_TAB=Deals # tab\nEMPTY=\n')
        self.assertEqual(env, {"PIPEDRIVE_API_TOKEN": "abc", "SHEET_TAB": "Deals", "EMPTY": ""})


if __name__ == "__main__":
    unittest.main()
