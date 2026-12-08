import json
import unittest
from urllib.parse import parse_qs, urlparse

from crmsync.fake_pipedrive import FakePipedrive
from crmsync.pipedrive import PipedriveClient, PipedriveError, retry_wait, rfc3339


class PipedriveClientTest(unittest.TestCase):
    def test_reads_every_page_with_the_cursor(self):
        fake = FakePipedrive(page_size=3)
        client = PipedriveClient("demo-agency", "tok", fake, sleep=lambda s: None)
        deals = list(client.deals())
        self.assertEqual(len(deals), 7)
        self.assertEqual(client.requests, 3)  # 3 + 3 + 1
        self.assertIn("cursor=", fake.calls[1])
        times = [d["update_time"] for d in deals]
        self.assertEqual(times, sorted(times))

    def test_request_shape(self):
        seen = {}

        def transport(method, url, headers, body):
            seen.update(url=url, headers=headers)
            return 200, {}, json.dumps({"success": True, "data": [], "additional_data": {"next_cursor": None}}).encode()

        client = PipedriveClient("https://acme.pipedrive.com", "secret-token", transport)
        list(client.deals(updated_since="2026-12-06T17:30:00.123+00:00"))
        url = urlparse(seen["url"])
        self.assertEqual(url.netloc, "acme.pipedrive.com")
        self.assertEqual(url.path, "/api/v2/deals")
        q = parse_qs(url.query)
        self.assertEqual(q["updated_since"], ["2026-12-06T17:30:00Z"])
        self.assertEqual(q["sort_by"], ["update_time"])
        self.assertEqual(q["limit"], ["500"])
        self.assertEqual(seen["headers"]["x-api-token"], "secret-token")
        self.assertNotIn("secret-token", seen["url"])

    def test_waits_and_retries_after_429(self):
        waits = []
        client = PipedriveClient("demo", "tok", FakePipedrive(rate_limit_once=True), sleep=waits.append)
        self.assertEqual(len(list(client.deals())), 7)
        self.assertEqual(waits, [1.5])
        self.assertEqual(client.retries, 1)

    def test_gives_up_after_max_retries(self):
        client = PipedriveClient("demo", "tok", lambda *a: (429, {}, b""), sleep=lambda s: None, max_retries=2)
        with self.assertRaisesRegex(PipedriveError, "429 after 3 tries"):
            list(client.deals())

    def test_bad_token_is_explained(self):
        client = PipedriveClient("demo", "tok", lambda *a: (401, {}, b'{"success":false}'))
        with self.assertRaisesRegex(PipedriveError, "rejected the API token"):
            client.stages()

    def test_missing_settings(self):
        with self.assertRaisesRegex(PipedriveError, "--offline"):
            PipedriveClient("", "", lambda *a: None)

    def test_helpers(self):
        self.assertEqual(rfc3339("2026-12-01 09:15:30"), "2026-12-01T09:15:30Z")
        self.assertEqual(rfc3339("2026-12-01T11:15:30+02:00"), "2026-12-01T09:15:30Z")
        self.assertEqual(retry_wait({"x-ratelimit-reset": "2"}, 0), 2.5)
        self.assertEqual(retry_wait({}, 3), 8.0)
        self.assertEqual(retry_wait({}, 10), 60.0)


if __name__ == "__main__":
    unittest.main()
