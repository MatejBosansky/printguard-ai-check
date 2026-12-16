"""Test doubles for PrintGuard, Claude and Pushbullet."""

from __future__ import annotations

import copy
import os
import shutil
import tempfile
import unittest

from app.config import Settings
from app.notifier import NotifyError
from app.printguard import PrintGuardError
from app.store import Store
from app.verifier import Verdict
from app.worker import Worker

START = 1_800_000_000.0


class Clock:
    def __init__(self, t: float = START) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakePrintGuard:
    def __init__(self) -> None:
        self.monitors_list = [self.monitor("m1", "c1", "p1")]
        self.printers_list = [self.printer("p1", "Printer One")]
        self.events_list: list[dict] = []
        self.snaps: dict[str, list[dict]] = {}
        self.snap_images: dict[str, bytes] = {}
        self.frames = {"c1": b"current-c1", "c2": b"current-c2"}
        self.fail: str | None = None
        self.calls: list[str] = []

    @staticmethod
    def monitor(monitor_id: str, camera_id: str, printer_id: str, watching: bool = True) -> dict:
        return {
            "id": monitor_id, "name": f"Monitor {monitor_id}", "camera_id": camera_id, "printer_id": printer_id,
            "enabled": True, "watching": watching, "threshold": 0.9, "result": {"score": 0.1, "ts": START},
        }

    @staticmethod
    def printer(printer_id: str, name: str, status: str = "printing") -> dict:
        return {
            "id": printer_id, "name": name, "provider": "bambu", "model": "H2C", "online": True,
            "device_state": {"status": status, "progress": 40.0, "job": "Benchy"},
        }

    def add_alert(self, monitor_id: str, ts: float, score: float = 0.95, snap: bool = True) -> None:
        self.events_list.append({"event": "alert", "monitor_id": monitor_id, "score": score, "action": "none", "ts": ts})
        if snap:
            snap_id = f"snap{int(ts)}"
            self.snaps.setdefault(monitor_id, []).append({"id": snap_id, "ts": ts, "score": score, "action": "none"})
            self.snap_images[snap_id] = f"alert-{monitor_id}-{int(ts)}".encode()

    def _check(self, name: str) -> None:
        self.calls.append(name)
        if self.fail:
            raise PrintGuardError(self.fail)

    def monitors(self):
        self._check("monitors")
        return copy.deepcopy(self.monitors_list)

    def printers(self):
        self._check("printers")
        return copy.deepcopy(self.printers_list)

    def cameras(self):
        self._check("cameras")
        return [{"id": "c1", "crop": {"x": 0.1, "y": 0.0, "w": 0.8, "h": 1.0}}, {"id": "c2", "crop": None}]

    def events(self):
        self._check("events")
        return copy.deepcopy(self.events_list)

    def history(self, monitor_id):
        self._check("history")
        return {"snaps": copy.deepcopy(self.snaps.get(monitor_id, []))}

    def snapshot(self, monitor_id, snap_id):
        self._check("snapshot")
        return self.snap_images.get(snap_id)

    def frame(self, camera_id):
        self._check("frame")
        return self.frames.get(camera_id)


class FakeVerifier:
    def __init__(self) -> None:
        self.verdicts: list[Verdict] = []
        self.calls: list[tuple] = []

    def check(self, photos, prompt, **kwargs):
        self.calls.append((list(photos), prompt, kwargs))
        if self.verdicts:
            return self.verdicts.pop(0)
        return Verdict(verdict="ok", confidence=0.9, reason="Flat first layers, nothing loose.", cost_usd=0.02, duration_s=6.0)

    def version(self):
        return "9.9.9 (Claude Code)"


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple] = []
        self.fail_photo = False
        self.fail_all = False

    def note(self, title, body):
        if self.fail_all:
            raise NotifyError("Pushbullet answered HTTP 500")
        self.sent.append(("note", title, body))

    def photo(self, title, body, jpeg, file_name="print.jpg"):
        if self.fail_all or self.fail_photo:
            raise NotifyError("upload failed")
        self.sent.append(("photo", title, body, jpeg))


class WorkerCase(unittest.TestCase):
    """Builds a Worker with fakes in a temporary data folder."""

    settings_patch: dict = {}

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="pgai-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.settings = Settings(os.path.join(self.dir, "config.json"), env={})
        self.settings.update({"pushbullet_token": "o.test", **self.settings_patch})
        self.store = Store(self.dir)
        self.pg = FakePrintGuard()
        self.ai = FakeVerifier()
        self.push = FakeNotifier()
        self.clock = Clock()
        self.worker = Worker(
            self.settings,
            self.store,
            self.ai,
            make_client=lambda cfg: self.pg,
            make_notifier=lambda cfg: self.push if cfg["pushbullet_token"] else None,
            clock=self.clock,
        )

    def checks(self, kind: str | None = None) -> list[dict]:
        return [c for c in self.store.recent_checks(500)[::-1] if kind is None or c["kind"] == kind]
