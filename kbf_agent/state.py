"""Small JSON file that survives restarts: known terminals, log offsets, timers."""
from __future__ import annotations

import json
import threading
from pathlib import Path


class State:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        with self._lock:
            return self.data.get(key, default)

    def set(self, key, value):
        with self._lock:
            self.data[key] = value
            self._save()

    def section(self, key) -> dict:
        with self._lock:
            return self.data.setdefault(key, {})

    def save(self):
        with self._lock:
            self._save()

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)
