"""Read settings from a .env file and the environment (environment wins)."""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def parse_env(text: str) -> dict:
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] in "\"'" and value[-1:] == value[:1] and len(value) >= 2:
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        out[key] = value
    return out


def load_settings(env_file: Path | None = None) -> dict:
    env_file = env_file or ROOT / ".env"
    settings = parse_env(env_file.read_text(encoding="utf-8")) if env_file.exists() else {}
    for key in list(settings) + [
        "PIPEDRIVE_COMPANY_DOMAIN", "PIPEDRIVE_API_TOKEN", "GOOGLE_SERVICE_ACCOUNT_FILE",
        "SHEET_ID", "SHEET_TAB", "WEBHOOK_USER", "WEBHOOK_PASSWORD",
    ]:
        if os.environ.get(key):
            settings[key] = os.environ[key]
    return settings
