"""Append-only JSON-lines audit log. Never holds keys, tokens or message text."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


class Audit:
    """Best effort: a failed write is counted, never turned into a failed request
    (the change it records may already be done)."""

    def __init__(self, path: Path | None):
        self._path = path
        self._lock = threading.Lock()
        self.events: list[dict] = []  # kept in memory too, for tests
        self.write_failures = 0

    def write(self, event: str, **fields) -> None:
        rec = {"ts": round(time.time(), 3), "event": event, **fields}
        with self._lock:
            self.events.append(rec)
            if self._path:
                try:
                    fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                    with os.fdopen(fd, "a") as f:
                        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
                except OSError:
                    self.write_failures += 1
