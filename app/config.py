"""Settings kept in ``config.json`` in the data folder and edited from the web UI.

Tokens are stored in the same file, which is written with mode 0600. They are
never sent back to the browser: the UI only learns whether each one is set.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
from typing import Any, Mapping

from . import cameras

SECRET_KEYS = ("printguard_token", "claude_oauth_token", "pushbullet_token")
EFFORTS = ("low", "medium", "high")
BOOL_KEYS = ("enabled", "attach_photo", "model_preview", "skip_zero_progress")
CHOICES: dict[str, tuple[str, ...]] = {
    "on_unsure": ("recheck", "send", "log"),
    "on_limit": ("wait", "send", "log"),
    "on_error": ("send", "retry", "log"),
}
"""What to do when Claude is unsure, when the hourly limit is reached and when a check fails."""
INT_RANGES: dict[str, tuple[int, int]] = {
    "idle_interval_min": (1, 120),
    "active_interval_s": (15, 600),
    "min_check_interval_min": (0, 60),
    "max_checks_per_hour": (1, 120),
    "ai_timeout_s": (30, 600),
    "keep_checks": (10, 2000),
}
SECRET_LABELS = {
    "printguard_token": "The PrintGuard API token",
    "claude_oauth_token": "The Claude Code token",
    "pushbullet_token": "The Pushbullet access token",
}
CLAUDE_TOKEN_RE = re.compile(r"^sk-ant-oat\d+-[A-Za-z0-9_\-]{20,}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9._\-\[\]]{1,64}$")
MONITOR_ID_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
ACCESS_CODE_RE = re.compile(r"^[A-Za-z0-9]{4,32}$")
URL_RE = re.compile(r"^https?://[^\s/]+(/\S*)?$")
MAX_NOTES = 2000


DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "printguard_url": "http://localhost:8010",
    "idle_interval_min": 10,
    "active_interval_s": 60,
    "min_check_interval_min": 3,
    "max_checks_per_hour": 10,
    "model": "opus",
    "effort": "low",
    "ai_timeout_s": 180,
    "on_unsure": "recheck",
    "on_limit": "wait",
    "on_error": "send",
    "skip_zero_progress": True,
    "attach_photo": True,
    "model_preview": True,
    "keep_checks": 200,
    "monitors": {},
    "printer_codes": {},
    "printguard_token": "",
    "claude_oauth_token": "",
    "pushbullet_token": "",
}


def defaults(env: Mapping[str, str] = os.environ) -> dict[str, Any]:
    """Returns the default settings, taking the PrintGuard URL from ``PRINTGUARD_URL`` when set."""
    cfg = copy.deepcopy(DEFAULTS)
    url = env.get("PRINTGUARD_URL", "").strip()
    if url:
        cfg["printguard_url"] = url.rstrip("/")
    return cfg


def clean_secret(value: str) -> str:
    """Drops the spaces and line breaks that copying a wrapped terminal line adds; tokens contain none."""
    return "".join(value.split())


def secret_problem(key: str, value: str) -> str | None:
    """Says what is wrong with a token, or None if it looks usable."""
    if not value:
        return None
    if not value.isascii():
        return "contains characters that are not part of a token: copy it from the terminal, not the masked text"
    if key == "claude_oauth_token" and not CLAUDE_TOKEN_RE.match(value):
        return "does not look like a token from claude setup-token, which starts with sk-ant-oat01-"
    return None


def monitor_settings(cfg: Mapping[str, Any], monitor_id: str) -> dict[str, Any]:
    """Returns one monitor's settings with defaults filled in."""
    return {"ai_check": True, "notes": "", "camera": {"preset": "auto"}, **cfg.get("monitors", {}).get(monitor_id, {})}


def apply_patch(current: Mapping[str, Any], patch: Any) -> dict[str, Any]:
    """Returns ``current`` with a patch from the UI applied.

    Numbers are clamped to their range. A secret set to an empty string keeps
    its stored value and ``None`` clears it. Unknown keys and wrong types are
    refused with ``ValueError``.
    """
    if not isinstance(patch, dict):
        raise ValueError("settings must be a JSON object")
    cfg = copy.deepcopy(dict(current))
    for key, value in patch.items():
        if key in BOOL_KEYS:
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
            cfg[key] = value
        elif key in INT_RANGES:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
                raise ValueError(f"{key} must be a number")
            low, high = INT_RANGES[key]
            cfg[key] = int(min(max(round(value), low), high))
        elif key == "printguard_url":
            if not isinstance(value, str) or not URL_RE.match(value.strip()):
                raise ValueError("printguard_url must start with http:// or https://")
            cfg[key] = value.strip().rstrip("/")
        elif key == "model":
            if not isinstance(value, str) or not MODEL_RE.match(value.strip()):
                raise ValueError("model must be an alias such as opus, or a model ID")
            cfg[key] = value.strip()
        elif key in CHOICES:
            if value not in CHOICES[key]:
                raise ValueError(f"{key} must be one of: {', '.join(CHOICES[key])}")
            cfg[key] = value
        elif key == "effort":
            if value not in EFFORTS:
                raise ValueError(f"effort must be one of: {', '.join(EFFORTS)}")
            cfg[key] = value
        elif key in SECRET_KEYS:
            if value is None:
                cfg[key] = ""
            elif isinstance(value, str):
                cleaned = clean_secret(value)
                if cleaned:
                    problem = secret_problem(key, cleaned)
                    if problem:
                        raise ValueError(f"{SECRET_LABELS[key]} {problem}")
                    cfg[key] = cleaned
            else:
                raise ValueError(f"{key} must be text")
        elif key == "monitors":
            cfg["monitors"] = _patch_monitors(cfg.get("monitors", {}), value)
        elif key == "printer_codes":
            cfg["printer_codes"] = _patch_codes(cfg.get("printer_codes", {}), value)
        else:
            raise ValueError(f"unknown setting {key!r}")
    return cfg


def _patch_monitors(current: Mapping[str, Any], patch: Any) -> dict[str, Any]:
    if not isinstance(patch, dict):
        raise ValueError("monitors must be an object")
    monitors = copy.deepcopy(dict(current))
    for monitor_id, entry_patch in patch.items():
        if not isinstance(monitor_id, str) or not MONITOR_ID_RE.match(monitor_id):
            raise ValueError(f"invalid monitor id {monitor_id!r}")
        if entry_patch is None:
            monitors.pop(monitor_id, None)
            continue
        if not isinstance(entry_patch, dict):
            raise ValueError("a monitor's settings must be an object")
        entry = dict(monitors.get(monitor_id, {}))
        for key, value in entry_patch.items():
            if key == "ai_check":
                if not isinstance(value, bool):
                    raise ValueError("ai_check must be true or false")
                entry[key] = value
            elif key == "camera":
                entry[key] = cameras.validate(value)
            elif key == "notes":
                if not isinstance(value, str):
                    raise ValueError("notes must be text")
                if len(value) > MAX_NOTES:
                    raise ValueError(f"notes are limited to {MAX_NOTES} characters")
                entry[key] = value.strip()
            else:
                raise ValueError(f"unknown monitor setting {key!r}")
        monitors[monitor_id] = entry
    return monitors


def _patch_codes(current: Mapping[str, Any], patch: Any) -> dict[str, str]:
    """Sets (text), keeps (empty text) or removes (None) printers' access codes."""
    if not isinstance(patch, dict):
        raise ValueError("printer_codes must be an object")
    codes = dict(current)
    for printer_id, value in patch.items():
        if not isinstance(printer_id, str) or not MONITOR_ID_RE.match(printer_id):
            raise ValueError(f"invalid printer id {printer_id!r}")
        if value is None:
            codes.pop(printer_id, None)
        elif isinstance(value, str):
            cleaned = clean_secret(value)
            if cleaned:
                if not ACCESS_CODE_RE.match(cleaned):
                    raise ValueError("The printer access code is the 8 letters or digits shown on the printer under network settings")
                codes[printer_id] = cleaned
        else:
            raise ValueError("an access code must be text")
    return codes


class Settings:
    """Thread-safe access to ``config.json``."""

    def __init__(self, path: str, env: Mapping[str, str] = os.environ) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._env = env
        self._cfg = defaults(env)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                stored = json.load(fh)
            if not isinstance(stored, dict):
                raise ValueError(f"{path} must hold a JSON object")
            for key in DEFAULTS:
                if key in stored:
                    self._cfg[key] = stored[key]
            # Settings from before the three choices: keep what they did.
            if "on_unsure" not in stored and "notify_unsure" in stored:
                self._cfg["on_unsure"] = "send" if stored["notify_unsure"] else "log"
            if "on_error" not in stored and "notify_ai_errors" in stored:
                self._cfg["on_error"] = "send" if stored["notify_ai_errors"] else "log"
        else:
            self._save(self._cfg)

    def get(self) -> dict[str, Any]:
        """Returns a copy of the settings, secrets included."""
        with self._lock:
            return copy.deepcopy(self._cfg)

    def public(self) -> dict[str, Any]:
        """Returns the settings for the browser: secrets replaced by whether they are set."""
        with self._lock:
            cfg = copy.deepcopy(self._cfg)
        problems = {key: secret_problem(key, clean_secret(str(cfg.get(key) or ""))) for key in SECRET_KEYS}
        cfg["secret_problems"] = {key: problem for key, problem in problems.items() if problem}
        secrets = {key: bool(cfg.pop(key)) for key in SECRET_KEYS}
        cfg["printer_codes_set"] = {pid: True for pid, code in (cfg.pop("printer_codes", None) or {}).items() if code}
        if not secrets["claude_oauth_token"] and self._env.get("CLAUDE_CODE_OAUTH_TOKEN"):
            secrets["claude_oauth_token"] = True
        cfg["secrets"] = secrets
        cfg["limits"] = {key: list(bounds) for key, bounds in INT_RANGES.items()}
        cfg["efforts"] = list(EFFORTS)
        cfg["choices"] = {key: list(values) for key, values in CHOICES.items()}
        cfg["camera_presets"] = cameras.catalogue()
        return cfg

    def update(self, patch: Any) -> dict[str, Any]:
        """Applies a patch, saves it and returns the public view."""
        with self._lock:
            new = apply_patch(self._cfg, patch)
            self._save(new)
            self._cfg = new
        return self.public()

    def _save(self, cfg: Mapping[str, Any]) -> None:
        folder = os.path.dirname(self.path) or "."
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".config-", dir=folder)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(cfg, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
