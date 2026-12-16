"""The polling loop.

Every ``idle_interval_min`` the worker asks PrintGuard whether the printer of
any enabled monitor is switched on (online). While one is, it polls every
``active_interval_s``, so an alert early in a print is seen within a minute. A
monitor without a printer counts as on while PrintGuard watches it. Only alerts
of monitors that PrintGuard is still watching are checked. New
alerts are queued per monitor, and Claude checks a monitor's newest queued
alert at most once every ``min_check_interval_min``; older alerts in the queue
are covered by that one check. A failure (and, if configured, an unsure
verdict or a failed AI check) goes to Pushbullet; an "ok" is only logged.
Beyond ``max_checks_per_hour`` AI runs in the last hour, alerts are forwarded
unchecked, so the limit never silences a real failure.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence

from .config import Settings, monitor_settings
from .notifier import NotifyError, Pushbullet
from . import cameras
from .previews import Previews, printer_host
from .printguard import PrintGuard, PrintGuardError
from .store import Store
from .verifier import ClaudeVerifier, Photo, Verdict, build_prompt

log = logging.getLogger(__name__)

HOUR_S = 3600.0
SNAP_MATCH_S = 5.0
STALE_S = 900.0
MAX_RETRIES = 3
"""How often a failed AI check is tried again (when on_error is "retry") before the alert is sent unchecked."""
RECHECK_AFTER_S = 180.0
"""The least wait before an unsure verdict is checked again (when on_unsure is "recheck")."""
"""Alerts older than this (or two idle intervals, if longer) when first read are ignored, e.g. after downtime."""
PROVIDERS = {
    "bambu": "Bambu Lab",
    "creality": "Creality",
    "elegoo": "Elegoo",
    "flashforge": "FlashForge",
    "klipper": "Klipper",
    "octoprint": "OctoPrint",
    "prusa": "Prusa",
    "ultimaker": "UltiMaker",
}


def _clock_time(ts: float, seconds: bool = True) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S" if seconds else "%H:%M")


def _duration(seconds: float) -> str:
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.0f} min"


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _context(monitor: Mapping[str, Any] | None, printer: Mapping[str, Any] | None, monitor_id: str) -> dict[str, Any]:
    monitor = monitor or {}
    printer = printer or {}
    state = printer.get("device_state") if isinstance(printer.get("device_state"), dict) else {}
    name = printer.get("name") or monitor.get("name") or monitor_id
    make = PROVIDERS.get(printer.get("provider"), printer.get("provider") or "")
    kind = " ".join(part for part in (make, printer.get("model") or "") if part)
    job = state.get("job")
    return {
        "monitor_name": monitor.get("name") or monitor_id,
        "printer_name": name,
        "printer_label": f"{name}, a {kind} 3D printer" if kind else name,
        "job": job if isinstance(job, str) and job else None,
        "progress": _number(state.get("progress")),
        "status": state.get("status"),
        "online": printer.get("online"),
    }


def printer_on(monitor: Mapping[str, Any], printer: Mapping[str, Any] | None) -> bool:
    """Whether an enabled monitor's printer is switched on (PrintGuard reports it online).

    A monitor with no printer in PrintGuard counts as on while PrintGuard watches it.
    """
    if not monitor.get("enabled"):
        return False
    if printer is not None:
        return bool(printer.get("online"))
    return bool(monitor.get("watching"))


def _closest_snap(snaps: Any, ts: float) -> dict[str, Any] | None:
    best = None
    for snap in snaps if isinstance(snaps, list) else []:
        if not isinstance(snap, dict) or not isinstance(snap.get("id"), str) or _number(snap.get("ts")) is None:
            continue
        gap = abs(snap["ts"] - ts)
        if gap <= SNAP_MATCH_S and (best is None or gap < abs(best["ts"] - ts)):
            best = snap
    return best


def notification_body(record: Mapping[str, Any]) -> str:
    """The text of a notification for a check record."""
    lines = []
    if record.get("verdict"):
        confidence = record.get("confidence")
        sure = f" ({confidence:.0%} sure)" if isinstance(confidence, float) else ""
        lines.append(f"AI: {record.get('reason') or record['verdict']}{sure}")
    if record.get("error"):
        lines.append(f"AI check failed: {record['error']}")
    if record.get("note"):
        lines.append(f"Not checked by AI: {record['note']}")
    if record.get("alerts"):
        count = record["alerts"]
        text = f"Detector: {count} alert{'s' if count != 1 else ''} since {_clock_time(record['first_alert_ts'], seconds=False)}"
        if record.get("top_score") is not None:
            text += f", top score {record['top_score']:.2f}"
        lines.append(text)
    if record.get("job"):
        progress = record.get("progress")
        lines.append(f"Job: {record['job']}" + (f" ({progress:.0f}% done)" if progress is not None else ""))
    return "\n".join(lines)


class Worker:
    """Finds new PrintGuard alerts, asks Claude about them and notifies."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        verifier: ClaudeVerifier,
        *,
        make_client: Callable[[Mapping[str, Any]], Any] | None = None,
        make_notifier: Callable[[Mapping[str, Any]], Any] | None = None,
        previews: Previews | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.previews = previews
        self.store = store
        self.verifier = verifier
        self._make_client = make_client or (lambda cfg: PrintGuard(cfg["printguard_url"], cfg["printguard_token"]))
        self._make_notifier = make_notifier or (lambda cfg: Pushbullet(cfg["pushbullet_token"]) if cfg["pushbullet_token"] else None)
        self._clock = clock
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._status_lock = threading.Lock()
        self._status: dict[str, Any] = {"mode": "starting", "error": None, "last_poll": None, "next_poll": None, "monitors": []}
        self.claude_version: str | None = None

    # The loop

    def wake(self) -> None:
        """Polls now instead of waiting for the next interval."""
        self._wake.set()

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                delay = self.tick()
            except Exception as exc:  # keep the loop alive and show the error in the UI
                log.exception("poll failed")
                delay = 60.0
                self._update_status(mode="error", error=f"internal error: {exc}")
            self._update_status(next_poll=self._clock() + delay)
            self._wake.wait(delay)
            self._wake.clear()

    def tick(self) -> float:
        """Runs one poll and returns the seconds until the next one."""
        with self._lock:
            return self._tick()

    def _tick(self) -> float:
        cfg = self.settings.get()
        now = self._clock()
        active_s = float(cfg["active_interval_s"])
        idle_s = cfg["idle_interval_min"] * 60.0
        state = self.store.state
        if not cfg["enabled"]:
            if state["last_alert_ts"] is not None or any(m.get("pending") for m in state["monitors"].values()):
                state["last_alert_ts"] = None  # start afresh when switched back on, without replaying old alerts
                for entry in state["monitors"].values():
                    entry["pending"] = []
                self.store.save_state()
            self._update_status(mode="paused", error=None, last_poll=now, monitors=[])
            return idle_s
        client = self._make_client(cfg)
        try:
            monitors = [m for m in client.monitors() or [] if isinstance(m, dict) and isinstance(m.get("id"), str)]
            printers = {p["id"]: p for p in client.printers() or [] if isinstance(p, dict) and isinstance(p.get("id"), str)}
            events = client.events()
        except PrintGuardError as exc:
            log.warning("%s", exc)
            self._update_status(mode="error", error=str(exc), last_poll=now)
            return active_s
        by_id = {m["id"]: m for m in monitors}
        watched = {mid for mid, m in by_id.items() if m.get("enabled") and m.get("watching")}
        self._collect(cfg, events if isinstance(events, list) else [], by_id, printers, watched)
        for monitor_id in list(state["monitors"]):
            self._handle(cfg, client, monitor_id, by_id, printers, watched)
        self.store.save_state()
        busy = any(printer_on(m, printers.get(m.get("printer_id"))) for m in monitors)
        self._prefetch(cfg, monitors, printers)
        self._update_status(
            mode="active" if busy else "idle",
            error=None,
            last_poll=now,
            monitors=self._monitor_rows(cfg, monitors, printers),
        )
        return active_s if busy else idle_s

    def _collect(self, cfg, events, by_id, printers, watched) -> None:
        alerts = sorted(
            (
                e for e in events
                if isinstance(e, dict) and e.get("event") == "alert"
                and _number(e.get("ts")) is not None and isinstance(e.get("monitor_id"), str)
            ),
            key=lambda e: e["ts"],
        )
        state = self.store.state
        if state["last_alert_ts"] is None:
            state["last_alert_ts"] = float(alerts[-1]["ts"]) if alerts else 0.0
            log.info("starting fresh: alerts older than this poll are ignored")
            return
        stale_before = self._clock() - max(STALE_S, 2 * cfg["idle_interval_min"] * 60.0)
        stale = 0
        for alert in alerts:
            if alert["ts"] <= state["last_alert_ts"]:
                continue
            state["last_alert_ts"] = float(alert["ts"])
            if alert["ts"] < stale_before:
                stale += 1  # from before the service was down or paused: too old to act on
                continue
            monitor_id = alert["monitor_id"]
            monitor = by_id.get(monitor_id)
            printer = printers.get(monitor.get("printer_id")) if monitor else None
            progress = _context(monitor, printer, monitor_id)["progress"] if printer else None
            item = {"ts": float(alert["ts"]), "score": _number(alert.get("score")), "progress": progress}
            if monitor_id in watched and cfg["skip_zero_progress"] and progress == 0:
                self._skip(cfg, monitor, printer, monitor_id, [item], "the print was at 0%: heating and levelling, nothing printed yet")
            elif monitor_id in watched:
                self.store.monitor(monitor_id)["pending"].append(item)
                log.info("alert on monitor %s, score %s", monitor_id, item["score"])
            else:
                self._skip(cfg, monitor, printer, monitor_id, [item], "the print was no longer running when the alert was read")
        if stale:
            log.info("ignored %d alerts older than %.0f minutes", stale, (self._clock() - stale_before) / 60)

    def _handle(self, cfg, client, monitor_id, by_id, printers, watched) -> None:
        entry = self.store.monitor(monitor_id)
        pending = entry["pending"]
        if not pending:
            return
        monitor = by_id.get(monitor_id)
        printer = printers.get(monitor.get("printer_id")) if monitor else None
        if monitor is None or monitor_id not in watched:
            self._skip(cfg, monitor, printer, monitor_id, pending, "the print ended before the check")
            self._settle(entry, 0.0)
            return
        if self._clock() < entry["next_check_at"]:
            return
        settings = monitor_settings(cfg, monitor_id)
        guard = cfg["min_check_interval_min"] * 60.0
        if not settings["ai_check"]:
            self._forward(cfg, client, monitor, printer, pending, "AI check is off for this printer")
        elif self.runs_last_hour() >= cfg["max_checks_per_hour"]:
            why = f"the limit of {cfg['max_checks_per_hour']} AI checks per hour was reached"
            if cfg["on_limit"] == "wait":
                entry["next_check_at"] = self._next_free_check(cfg["max_checks_per_hour"])
                entry["waiting"] = "limit"
                return
            if cfg["on_limit"] == "send":
                self._forward(cfg, client, monitor, printer, pending, why)
            else:
                self._skip(cfg, monitor, printer, monitor_id, pending, why)
        elif not self._ai_check(cfg, client, monitor, printer, settings, pending, entry):
            return  # kept for a retry or a recheck, which _ai_check scheduled
        self._settle(entry, guard)

    def _settle(self, entry: dict[str, Any], guard_s: float) -> None:
        """Clears a monitor's handled alerts and starts its guard."""
        entry["pending"] = []
        entry["retries"] = 0
        entry["recheck"] = False
        entry["waiting"] = None
        entry["next_check_at"] = self._clock() + guard_s

    def _next_free_check(self, limit: int) -> float:
        """When the oldest AI run that counts against the hourly limit drops out of the hour."""
        runs = sorted(t for t in self.store.state["ai_runs"] if self._clock() - t < HOUR_S)
        if len(runs) < limit:
            return self._clock()
        return runs[len(runs) - limit] + HOUR_S + 1.0

    # Checks

    def _ai_check(self, cfg, client, monitor, printer, settings, pending, entry) -> bool:
        """Checks the newest pending alert; returns False when the alerts are kept for a retry or a recheck."""
        newest = max(pending, key=lambda a: a["ts"])
        photos = self._photos(client, monitor, newest)
        ctx = _context(monitor, printer, monitor["id"])
        if photos:
            photos = photos + self._preview_photos(cfg, client, monitor, printer, settings, photos)
            prompt = build_prompt(
                photos,
                printer=ctx["printer_label"],
                job=ctx["job"],
                progress=ctx["progress"],
                notes=settings["notes"],
                alert_score=max((a["score"] for a in pending if a["score"] is not None), default=None),
            )
            verdict = self._ask(cfg, photos, prompt)
        else:
            verdict = Verdict(error="PrintGuard had no photo for this alert")
        record = self._record("ai", monitor, printer, monitor["id"], pending, verdict=verdict)
        if entry.get("recheck"):
            record["note"] = "second look after an unsure verdict"
        images = {photo.name: photo.jpeg for photo in photos}
        log.info("monitor %s: verdict %s, %s", monitor["id"], verdict.verdict or "error", verdict.reason or verdict.error)
        guard = cfg["min_check_interval_min"] * 60.0
        keep = None  # the state a monitor waits in when the alerts are kept
        notify, title = False, ""
        if verdict.error:
            title = "PrintGuard alert (AI check failed)"
            if cfg["on_error"] == "retry" and entry.get("retries", 0) < MAX_RETRIES:
                entry["retries"] = entry.get("retries", 0) + 1
                keep, record["action"] = "retry", "retry_later"
            else:
                notify = cfg["on_error"] != "log"
                if cfg["on_error"] == "retry":
                    title = f"PrintGuard alert (AI check failed {MAX_RETRIES + 1} times)"
        elif verdict.verdict == "failure":
            notify, title = True, "Print failure"
        elif verdict.verdict == "unsure":
            title = "Possible print problem"
            if cfg["on_unsure"] == "recheck" and not entry.get("recheck"):
                entry["recheck"] = True
                keep, record["action"] = "recheck", "recheck_later"
            else:
                notify = cfg["on_unsure"] != "log"
        if notify:
            self._notify(cfg, record, f"{title}: {ctx['printer_name']}", images)
        elif record["action"] is None:
            record["action"] = "suppressed"
        self.store.add_check(record, images, cfg["keep_checks"])
        if keep:
            entry["waiting"] = keep
            entry["next_check_at"] = self._clock() + max(guard, RECHECK_AFTER_S)
            return False
        return True

    def _forward(self, cfg, client, monitor, printer, pending, why: str) -> None:
        newest = max(pending, key=lambda a: a["ts"])
        photos = self._photos(client, monitor, newest) if cfg["attach_photo"] else []
        images = {photo.name: photo.jpeg for photo in photos}
        record = self._record("forwarded", monitor, printer, monitor["id"], pending, note=why)
        log.info("monitor %s: forwarding unchecked, %s", monitor["id"], why)
        self._notify(cfg, record, f"PrintGuard alert: {_context(monitor, printer, monitor['id'])['printer_name']}", images)
        self.store.add_check(record, images, cfg["keep_checks"])

    def _skip(self, cfg, monitor, printer, monitor_id, pending, why: str) -> None:
        record = self._record("skipped", monitor, printer, monitor_id, pending, note=why)
        record["action"] = "skipped"
        log.info("monitor %s: skipped, %s", monitor_id, why)
        self.store.add_check(record, {}, cfg["keep_checks"])

    def _photos(self, client, monitor, newest) -> list[Photo]:
        photos: list[Photo] = []
        try:
            history = client.history(monitor["id"])
            snap = _closest_snap(history.get("snaps") if isinstance(history, dict) else None, newest["ts"])
            jpeg = client.snapshot(monitor["id"], snap["id"]) if snap else None
            if jpeg:
                photos.append(Photo("alert", jpeg, f"the frame that triggered the alert, taken at {_clock_time(newest['ts'])}"))
        except PrintGuardError as exc:
            log.warning("no alert photo for monitor %s: %s", monitor["id"], exc)
        camera_id = monitor.get("camera_id")
        try:
            jpeg = client.frame(camera_id) if camera_id else None
            if jpeg:
                taken = self._clock()
                gap = f", {_duration(max(taken - newest['ts'], 0))} after the alert" if photos else ""
                photos.append(Photo("current", jpeg, f"the latest frame, taken at {_clock_time(taken)}{gap}"))
        except PrintGuardError as exc:
            log.warning("no current frame for monitor %s: %s", monitor["id"], exc)
        return photos

    def _prefetch(self, cfg, monitors, printers) -> None:
        """Starts fetching the sliced file of every Bambu Lab print that is running, so checks find it ready."""
        if self.previews is None or not cfg["model_preview"]:
            return
        for monitor in monitors:
            printer = printers.get(monitor.get("printer_id"))
            host = printer_host(printer)
            code = cfg["printer_codes"].get(monitor.get("printer_id") or "")
            state = (printer or {}).get("device_state") or {}
            if host and code and state.get("status") in ("printing", "preparing") and state.get("job"):
                self.previews.prefetch(printer["id"], host, state["job"], code)

    def _preview_photos(self, cfg, client, monitor, printer, settings, photos) -> list[Photo]:
        """The drawing of the sliced print and the slicer's picture, when they can be had."""
        if self.previews is None or not cfg["model_preview"] or printer is None:
            return []
        host = printer_host(printer)
        code = cfg["printer_codes"].get(printer.get("id") or "")
        ctx = _context(monitor, printer, monitor["id"])
        if not (host and code and ctx["job"]):
            return []
        try:
            camera, _ = cameras.resolve(settings.get("camera"), printer)
            reference = next((p.jpeg for p in photos if p.name == "current"), None) or next((p.jpeg for p in photos), None)
            return self.previews.photos(
                printer["id"], host, ctx["job"], code, ctx["progress"],
                camera=camera, crop=self._camera_crop(client, monitor.get("camera_id")), reference=reference,
            )
        except Exception:  # the preview is a help, never a reason for a check to fail
            log.exception("model preview failed")
            return []

    @staticmethod
    def _camera_crop(client, camera_id) -> tuple[float, float, float, float]:
        """PrintGuard's crop of a camera as fractions (x, y, w, h); the whole frame when unknown."""
        try:
            for camera in client.cameras() or []:
                crop = camera.get("crop") if isinstance(camera, dict) and camera.get("id") == camera_id else None
                if isinstance(crop, dict):
                    values = tuple(float(crop.get(k, d)) for k, d in (("x", 0), ("y", 0), ("w", 1), ("h", 1)))
                    if values[2] > 0 and values[3] > 0:
                        return values
        except (PrintGuardError, TypeError, ValueError):
            pass
        return (0.0, 0.0, 1.0, 1.0)

    def _ask(self, cfg, photos: Sequence[Photo], prompt: str) -> Verdict:
        self.store.state["ai_runs"].append(self._clock())
        return self.verifier.check(
            photos,
            prompt,
            model=cfg["model"],
            effort=cfg["effort"],
            timeout_s=cfg["ai_timeout_s"],
            oauth_token=cfg["claude_oauth_token"],
        )

    def _record(self, kind, monitor, printer, monitor_id, pending, *, verdict: Verdict | None = None, note: str | None = None) -> dict[str, Any]:
        ctx = _context(monitor, printer, monitor_id)
        scores = [a["score"] for a in pending if a.get("score") is not None]
        record: dict[str, Any] = {
            "ts": self._clock(),
            "kind": kind,
            "monitor_id": monitor_id,
            "monitor": ctx["monitor_name"],
            "printer": ctx["printer_name"],
            "alerts": len(pending),
            "first_alert_ts": min((a["ts"] for a in pending), default=None),
            "last_alert_ts": max((a["ts"] for a in pending), default=None),
            "top_score": max(scores) if scores else None,
            "job": ctx["job"],
            "progress": ctx["progress"],
            "note": note,
            "action": None,
            "notify_error": None,
        }
        if verdict is not None:
            record.update(verdict.as_dict())
        return record

    def _notify(self, cfg, record: dict[str, Any], title: str, images: Mapping[str, bytes]) -> None:
        notifier = self._make_notifier(cfg)
        if notifier is None:
            record["action"] = "not_configured"
            record["notify_error"] = "the Pushbullet access token is not set"
            log.warning("cannot notify: the Pushbullet access token is not set")
            return
        body = notification_body(record)
        photo = images.get("current") or images.get("alert")
        try:
            if cfg["attach_photo"] and photo:
                try:
                    notifier.photo(title, body, photo, file_name=datetime.now().strftime("print-%Y%m%d-%H%M%S.jpg"))
                except NotifyError as exc:
                    log.warning("photo push failed, sending text only: %s", exc)
                    notifier.note(title, body)
            else:
                notifier.note(title, body)
            record["action"] = "notified"
        except NotifyError as exc:
            log.error("notification failed: %s", exc)
            record["action"] = "notify_failed"
            record["notify_error"] = str(exc)

    # Manual actions from the UI

    def test_ai(self, monitor_id: str) -> dict[str, Any]:
        """Runs an AI check on a camera's current frame and logs it as a test."""
        with self._lock:
            cfg = self.settings.get()
            client = self._make_client(cfg)
            monitor = next((m for m in client.monitors() or [] if isinstance(m, dict) and m.get("id") == monitor_id), None)
            if monitor is None:
                raise ValueError(f"PrintGuard has no monitor {monitor_id!r}")
            printers = {p.get("id"): p for p in client.printers() or [] if isinstance(p, dict)}
            printer = printers.get(monitor.get("printer_id"))
            jpeg = client.frame(monitor["camera_id"]) if monitor.get("camera_id") else None
            if not jpeg:
                raise ValueError("the camera has no frame right now")
            settings = monitor_settings(cfg, monitor_id)
            photos = [Photo("current", jpeg, f"the latest frame, taken at {_clock_time(self._clock())}")]
            photos += self._preview_photos(cfg, client, monitor, printer, settings, photos)
            ctx = _context(monitor, printer, monitor_id)
            prompt = build_prompt(
                photos,
                printer=ctx["printer_label"],
                job=ctx["job"],
                progress=ctx["progress"],
                notes=settings["notes"],
                test=True,
            )
            verdict = self._ask(cfg, photos, prompt)
            self.store.save_state()
            record = self._record("test", monitor, printer, monitor_id, [], verdict=verdict)
            record["action"] = "none"
            return self.store.add_check(record, {photo.name: photo.jpeg for photo in photos}, cfg["keep_checks"])

    def test_notify(self) -> None:
        notifier = self._make_notifier(self.settings.get())
        if notifier is None:
            raise ValueError("set the Pushbullet access token first")
        notifier.note("PrintGuard AI Check", "Test notification: confirmed print failures will arrive like this.")

    # Status for the UI

    def runs_last_hour(self) -> int:
        now = self._clock()
        runs = [t for t in self.store.state["ai_runs"] if now - t < HOUR_S]
        self.store.state["ai_runs"] = runs
        return len(runs)

    def status(self) -> dict[str, Any]:
        with self._status_lock:
            status = copy.deepcopy(self._status)
        now = self._clock()
        status["ai_runs_last_hour"] = sum(1 for t in list(self.store.state["ai_runs"]) if now - t < HOUR_S)
        status["claude_version"] = self.claude_version
        status["now"] = now
        return status

    @staticmethod
    def _camera_row(settings, printer) -> dict[str, Any]:
        camera, preset = cameras.resolve(settings.get("camera"), printer)
        return {
            "choice": (settings.get("camera") or {}).get("preset", "auto"),
            "preset": preset,
            "auto": cameras.auto_preset(printer),
            **camera.as_dict(),
        }

    def _update_status(self, **changes: Any) -> None:
        with self._status_lock:
            self._status.update(changes)

    def _monitor_rows(self, cfg, monitors, printers) -> list[dict[str, Any]]:
        rows = []
        for monitor in monitors:
            printer = printers.get(monitor.get("printer_id"))
            ctx = _context(monitor, printer, monitor["id"])
            entry = self.store.state["monitors"].get(monitor["id"], {})
            settings = monitor_settings(cfg, monitor["id"])
            rows.append(
                {
                    "id": monitor["id"],
                    "name": ctx["monitor_name"],
                    "printer": ctx["printer_name"],
                    "printer_online": ctx["online"],
                    "printer_status": ctx["status"],
                    "progress": ctx["progress"],
                    "job": ctx["job"],
                    "enabled": bool(monitor.get("enabled")),
                    "watching": bool(monitor.get("watching")),
                    "printer_on": printer_on(monitor, printer),
                    "camera_id": monitor.get("camera_id"),
                    "printer_id": monitor.get("printer_id"),
                    "ai_check": settings["ai_check"],
                    "notes": settings["notes"],
                    "pending": len(entry.get("pending", [])),
                    "waiting": entry.get("waiting"),
                    "next_check_at": entry.get("next_check_at") or None,
                    "score": _number((monitor.get("result") or {}).get("score")),
                    "threshold": _number(monitor.get("threshold")),
                    "provider": (printer or {}).get("provider"),
                    "code_set": bool(cfg["printer_codes"].get(monitor.get("printer_id") or "")),
                    "preview": self.previews.status(printer["id"]) if self.previews and printer else None,
                    "camera": self._camera_row(settings, printer),
                }
            )
        return rows
