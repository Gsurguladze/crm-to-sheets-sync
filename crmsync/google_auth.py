"""Google service-account sign-in without the Google SDK.

Google's OAuth "JWT bearer" flow needs an RS256 signature (RSA PKCS#1 v1.5 + SHA-256).
Python's standard library has no RSA, so the signature is computed here with Python's
own big-integer maths. PKCS#1 v1.5 signatures are deterministic, which lets the tests
check every byte against OpenSSL.

The private key is read from the service-account JSON file and never printed or logged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import urlencode

from .httpx import error_message, parse_json

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class GoogleAuthError(RuntimeError):
    pass


# --- minimal DER reader (only what RSA private keys need) -------------------------------

def _read_tlv(data: bytes, pos: int):
    tag = data[pos]
    length = data[pos + 1]
    pos += 2
    if length & 0x80:
        n = length & 0x7F
        length = int.from_bytes(data[pos:pos + n], "big")
        pos += n
    return tag, data[pos:pos + length], pos + length


def _sequence_items(data: bytes):
    items, pos = [], 0
    while pos < len(data):
        tag, value, pos = _read_tlv(data, pos)
        items.append((tag, value))
    return items


def rsa_private_numbers(pem: str):
    """Return (n, d) from a PKCS#8 ("PRIVATE KEY") or PKCS#1 ("RSA PRIVATE KEY") PEM."""
    lines = [ln.strip() for ln in pem.strip().splitlines() if ln.strip() and not ln.startswith("-----")]
    der = base64.b64decode("".join(lines))
    tag, body, _ = _read_tlv(der, 0)
    if tag != 0x30:
        raise GoogleAuthError("private key is not a DER sequence")
    items = _sequence_items(body)
    if len(items) > 1 and items[1][0] == 0x30:
        # PKCS#8: version, algorithm, OCTET STRING holding the PKCS#1 key
        octet = next((v for t, v in items if t == 0x04), None)
        if octet is None:
            raise GoogleAuthError("PKCS#8 key without an RSA key inside")
        _, body, _ = _read_tlv(octet, 0)
        items = _sequence_items(body)
    ints = [int.from_bytes(v, "big") for t, v in items if t == 0x02]
    if len(ints) < 4:
        raise GoogleAuthError("not an RSA private key")
    _version, n, _e, d = ints[:4]
    return n, d


def rs256_sign(message: bytes, pem: str) -> bytes:
    n, d = rsa_private_numbers(pem)
    k = (n.bit_length() + 7) // 8
    t = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    if k < len(t) + 11:
        raise GoogleAuthError("RSA key too short")
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def build_jwt(client_email: str, private_key: str, token_uri: str = TOKEN_URI,
              scope: str = SCOPE, now: int | None = None) -> str:
    now = int(now if now is not None else time.time())
    header = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = b64url(json.dumps({"iss": client_email, "scope": scope, "aud": token_uri,
                                "iat": now, "exp": now + 3600}, separators=(",", ":")).encode())
    signing_input = f"{header}.{claims}".encode("ascii")
    return f"{header}.{claims}.{b64url(rs256_sign(signing_input, private_key))}"


def load_service_account(path: str) -> dict:
    if not path:
        raise GoogleAuthError("GOOGLE_SERVICE_ACCOUNT_FILE is not set. Add the path to .env.")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except OSError as err:
        raise GoogleAuthError(f"cannot read the service account file: {err.strerror}") from None
    if not data.get("client_email") or not data.get("private_key"):
        raise GoogleAuthError("the service account file has no client_email/private_key")
    return data


class TokenSource:
    """Gets an access token and reuses it until 60 seconds before it expires."""

    def __init__(self, service_account: dict, transport, clock=time.time):
        self.sa = service_account
        self.transport = transport
        self.clock = clock
        self._token = None
        self._expires = 0.0

    @property
    def client_email(self) -> str:
        return self.sa["client_email"]

    def token(self) -> str:
        if self._token and self.clock() < self._expires - 60:
            return self._token
        uri = self.sa.get("token_uri") or TOKEN_URI
        assertion = build_jwt(self.sa["client_email"], self.sa["private_key"], uri, now=int(self.clock()))
        body = urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                          "assertion": assertion}).encode()
        status, _, resp = self.transport("POST", uri, {"content-type": "application/x-www-form-urlencoded"}, body)
        data = parse_json(resp) or {}
        if status != 200 or "access_token" not in data:
            raise GoogleAuthError(f"Google sign-in failed ({status}): {error_message(resp)}")
        self._token = data["access_token"]
        self._expires = self.clock() + float(data.get("expires_in", 3600))
        return self._token
