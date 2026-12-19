"""Aiku File to Link — Telegram direct download and Aiku Player streaming."""

import time

__version__ = "1.0.0"
STARTED_AT = time.monotonic()


def uptime_seconds() -> int:
    return max(0, int(time.monotonic() - STARTED_AT))
