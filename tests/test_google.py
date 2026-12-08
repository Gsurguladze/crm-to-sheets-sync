import base64
import json
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, unquote

from crmsync.google_auth import (SHA256_DIGEST_INFO, GoogleAuthError, TokenSource, build_jwt,
                                 rs256_sign, rsa_private_numbers)
from crmsync.sheet_plan import Plan
from crmsync.targets import SheetError, SheetsTarget

# --- a throwaway RSA key made in the test itself (nothing secret is stored in the repo) ---


def _is_probable_prime(n, rounds=24):
    if n < 4:
        return n in (2, 3)
    for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, s = n - 1, 0
    while d % 2 == 0:
        d, s = d // 2, s + 1
    rng = random.Random(n)
    for _ in range(rounds):
        x = pow(rng.randrange(2, n - 2), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits, rng):
    while True:
        c = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(c):
            return c


def _der_len(n):
    if n < 128:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _der(tag, body):
    return bytes([tag]) + _der_len(len(body)) + body


def _der_int(v):
    b = v.to_bytes(v.bit_length() // 8 + 1, "big")
    return _der(0x02, b)


def make_key(bits=1024, seed=7):
    rng = random.Random(seed)
    e = 65537
    while True:
        p, q = _prime(bits // 2, rng), _prime(bits // 2, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            break
    n, d = p * q, pow(e, -1, phi)
    pkcs1 = _der(0x30, b"".join(_der_int(x) for x in (0, n, e, d, p, q, d % (p - 1), d % (q - 1), pow(q, -1, p))))
    alg = _der(0x30, _der(0x06, bytes.fromhex("2a864886f70d010101")) + b"\x05\x00")
    pkcs8 = _der(0x30, _der_int(0) + alg + _der(0x04, pkcs1))

    def pem(der, label):
        b64 = base64.b64encode(der).decode()
        return f"-----BEGIN {label}-----\n" + "\n".join(b64[i:i + 64] for i in range(0, len(b64), 64)) + f"\n-----END {label}-----\n"

    return {"n": n, "e": e, "d": d, "pkcs8": pem(pkcs8, "PRIVATE KEY"), "pkcs1": pem(pkcs1, "RSA PRIVATE KEY")}


KEY = make_key()


class Rs256Test(unittest.TestCase):
    def test_parses_both_key_formats(self):
        self.assertEqual(rsa_private_numbers(KEY["pkcs8"]), (KEY["n"], KEY["d"]))
        self.assertEqual(rsa_private_numbers(KEY["pkcs1"]), (KEY["n"], KEY["d"]))

    def test_signature_verifies_with_the_public_key(self):
        import hashlib
        msg = b"header.claims"
        sig = rs256_sign(msg, KEY["pkcs8"])
        k = (KEY["n"].bit_length() + 7) // 8
        em = pow(int.from_bytes(sig, "big"), KEY["e"], KEY["n"]).to_bytes(k, "big")
        self.assertTrue(em.startswith(b"\x00\x01\xff"))
        self.assertTrue(em.endswith(SHA256_DIGEST_INFO + hashlib.sha256(msg).digest()))

    @unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
    def test_signature_is_byte_identical_to_openssl(self):
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "k.pem"
            subprocess.run(["openssl", "genrsa", "-out", str(key_file), "2048"], check=True, capture_output=True)
            msg_file = Path(tmp) / "m.txt"
            msg_file.write_bytes(b"eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJ4In0")
            expected = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key_file), str(msg_file)],
                                      check=True, capture_output=True).stdout
            self.assertEqual(rs256_sign(msg_file.read_bytes(), key_file.read_text()), expected)

    def test_jwt_claims(self):
        jwt = build_jwt("bot@demo.iam.gserviceaccount.com", KEY["pkcs8"], now=1000)
        head, claims, _ = jwt.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(head))), {"alg": "RS256", "typ": "JWT"})
        c = json.loads(base64.urlsafe_b64decode(pad(claims)))
        self.assertEqual(c["scope"], "https://www.googleapis.com/auth/spreadsheets")
        self.assertEqual((c["iat"], c["exp"]), (1000, 4600))

    def test_garbage_key(self):
        with self.assertRaises(Exception):
            rs256_sign(b"x", "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----")


SA = {"client_email": "bot@demo.iam.gserviceaccount.com", "private_key": KEY["pkcs8"],
      "token_uri": "https://oauth2.googleapis.com/token"}


class FakeGoogle:
    def __init__(self, existing_tab=True, values=None, fail=None):
        self.calls = []
        self.existing_tab = existing_tab
        self.values = values or []
        self.fail = fail

    def __call__(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers, body))
        if url.startswith("https://oauth2.googleapis.com/token"):
            form = parse_qs(body.decode())
            assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
            return 200, {}, b'{"access_token":"ya29.test","expires_in":3600}'
        if self.fail:
            return self.fail, {}, b'{"error":{"message":"The caller does not have permission"}}'
        if method == "GET" and "/values/" in url:
            if not self.existing_tab:
                return 400, {}, b'{"error":{"message":"Unable to parse range: \'Deals\'!A1:ZZ"}}'
            return 200, {}, json.dumps({"values": self.values}).encode()
        return 200, {}, b"{}"


class SheetsTargetTest(unittest.TestCase):
    def test_token_is_reused_until_it_expires(self):
        g, now = FakeGoogle(), [0.0]
        ts = TokenSource(SA, g, clock=lambda: now[0])
        self.assertEqual(ts.token(), "ya29.test")
        ts.token()
        self.assertEqual(len(g.calls), 1)
        now[0] = 3600 - 30
        ts.token()
        self.assertEqual(len(g.calls), 2)

    def test_missing_tab_is_created(self):
        g = FakeGoogle(existing_tab=False)
        t = SheetsTarget("SHEET123456", "Deals", TokenSource(SA, g), g)
        self.assertEqual(t.read(), [])
        add = json.loads(g.calls[-1][3])
        self.assertEqual(add["requests"][0]["addSheet"]["properties"]["title"], "Deals")
        get_url = g.calls[1][1]
        self.assertIn("valueRenderOption=FORMULA", get_url)
        self.assertIn("'Deals'!A1:ZZ", unquote(get_url))

    def test_write_sends_one_batch_with_a1_ranges(self):
        g = FakeGoogle()
        t = SheetsTarget("SHEET123456", "Deals", TokenSource(SA, g), g)
        t.write(Plan(writes=[(0, 0, ["Deal ID", "Title"]), (4, 27, ["'-15% promo", 900])]))
        method, url, headers, body = g.calls[-1]
        self.assertTrue(url.endswith("/SHEET123456/values:batchUpdate"))
        self.assertEqual(headers["authorization"], "Bearer ya29.test")
        payload = json.loads(body)
        self.assertEqual(payload["valueInputOption"], "USER_ENTERED")
        self.assertEqual([d["range"] for d in payload["data"]], ["'Deals'!A1:B1", "'Deals'!AB5:AC5"])
        t.write(Plan())
        self.assertEqual(len(g.calls), 2)  # an empty plan sends nothing

    def test_permission_problem_is_explained(self):
        g = FakeGoogle(fail=403)
        t = SheetsTarget("SHEET123456", "Deals", TokenSource(SA, g), g)
        with self.assertRaisesRegex(SheetError, "Share the spreadsheet with bot@demo"):
            t.read()

    def test_failed_sign_in(self):
        ts = TokenSource(SA, lambda *a: (400, {}, b'{"error":"invalid_grant"}'))
        with self.assertRaisesRegex(GoogleAuthError, "invalid_grant"):
            ts.token()


if __name__ == "__main__":
    unittest.main()
