#!/usr/bin/env python3
"""Ping hosted WireUp URLs so Render free web services do not idle to sleep.

The Render Blueprint runs this every 14 minutes as the `wireup-keepalive` cron
job. Any HTTP response (even 401) means the service woke up; only connection
errors and 5xx responses fail.
"""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

TIMEOUT_SECONDS = 25
DEFAULT_HEALTH_URL = "https://wireup-agent.onrender.com/health"


def configured_urls() -> list[str]:
    raw = (
        os.getenv("SELF_PING_URLS")
        or os.getenv("SELF_PING_URL")
        or DEFAULT_HEALTH_URL
    )
    return [item.strip() for item in raw.replace("\n", ",").split(",") if item.strip()]


def ping(url: str) -> bool:
    request = urllib.request.Request(url, headers={"User-Agent": "wireup-keepalive/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            status = response.status
            print(f"{url} -> HTTP {status}")
            return status < 500
    except urllib.error.HTTPError as exc:
        print(f"{url} -> HTTP {exc.code}")
        return exc.code < 500
    except Exception as exc:
        print(f"{url} -> failed: {type(exc).__name__}: {exc}")
        return False


def main() -> int:
    urls = configured_urls()
    if not urls:
        print("Set SELF_PING_URL (or SELF_PING_URLS) to the hosted health URL.", file=sys.stderr)
        return 2
    return 0 if all(ping(url) for url in urls) else 1


if __name__ == "__main__":
    raise SystemExit(main())
