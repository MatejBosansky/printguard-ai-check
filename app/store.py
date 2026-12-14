"""Run state and the log of checks, kept in the data folder.

``state.json`` holds the newest alert already seen, each monitor's pending
alerts and earliest next check, and the times of recent AI runs (for the hourly
limit). ``checks.json`` holds the log shown in the UI, and ``checks/`` the
photos each check used.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import tempfile
import threading
import time
from typing import Any, Mapping

CHECK_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")
IMAGE_NAMES = ("alert", "current", "expected", "finished")


def _write_json(path: str, data: Any) -> None:
    folder = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_json(path: str, fallback: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return copy.deepcopy(fallback)


class Store:
    """The worker's persistent state and the check log."""

    def __init__(self, data_dir: str) -> None:
        self.dir = data_dir
        self.checks_dir = os.path.join(data_dir, "checks")
        os.makedirs(self.checks_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._state_path = os.path.join(data_dir, "state.json")
        self._checks_path = os.path.join(data_dir, "checks.json")
        self.state: dict[str, Any] = _read_json(self._state_path, {})
        self.state.setdefault("last_alert_ts", None)
        self.state.setdefault("monitors", {})
        self.state.setdefault("ai_runs", [])
        self._checks: list[dict[str, Any]] = _read_json(self._checks_path, [])

    def monitor(self, monitor_id: str) -> dict[str, Any]:
        """Returns a monitor's mutable state, creating it on first use."""
        entry = self.state["monitors"].setdefault(monitor_id, {})
        entry.setdefault("pending", [])
        entry.setdefault("next_check_at", 0.0)
        return entry

    def save_state(self) -> None:
        with self._lock:
            _write_json(self._state_path, self.state)

    def add_check(self, record: Mapping[str, Any], images: Mapping[str, bytes], keep: int) -> dict[str, Any]:
        """Stores a check with its photos and drops the oldest beyond ``keep``."""
        check = dict(record)
        check["id"] = time.strftime("%Y%m%d-%H%M%S", time.localtime(check.get("ts", time.time()))) + "-" + secrets.token_hex(2)
        check["images"] = []
        for name in IMAGE_NAMES:
            jpeg = images.get(name)
            if jpeg:
                with open(self._image_file(check["id"], name), "wb") as fh:
                    fh.write(jpeg)
                check["images"].append(name)
        with self._lock:
            self._checks.append(check)
            dropped = self._checks[:-keep] if len(self._checks) > keep else []
            self._checks = self._checks[-keep:]
            _write_json(self._checks_path, self._checks)
        for old in dropped:
            for name in old.get("images", []):
                try:
                    os.unlink(self._image_file(old["id"], name))
                except FileNotFoundError:
                    pass
        return check

    def recent_checks(self, limit: int = 50) -> list[dict[str, Any]]:
        """Returns the newest checks first."""
        with self._lock:
            return copy.deepcopy(self._checks[-limit:][::-1])

    def image_path(self, check_id: str, name: str) -> str | None:
        """Returns the file of a check's photo, or None for an unknown or malformed id."""
        if not CHECK_ID_RE.match(check_id) or name not in IMAGE_NAMES:
            return None
        path = self._image_file(check_id, name)
        return path if os.path.isfile(path) else None

    def _image_file(self, check_id: str, name: str) -> str:
        return os.path.join(self.checks_dir, f"{check_id}-{name}.jpg")
