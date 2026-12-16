"""A small client for the read-only part of the PrintGuard REST API (``/api/v1``)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

MAX_BODY = 40 * 1024 * 1024


class PrintGuardError(RuntimeError):
    """PrintGuard could not be reached or refused a request."""


class PrintGuard:
    """Reads monitors, printers, alerts and photos from a PrintGuard hub."""

    def __init__(self, base_url: str, token: str = "", timeout: float = 20.0, opener: Callable[..., Any] | None = None) -> None:
        self.base = base_url.rstrip("/") + "/api/v1"
        self.token = token
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen

    def monitors(self) -> list[dict[str, Any]]:
        return self._json("/monitors")

    def printers(self) -> list[dict[str, Any]]:
        return self._json("/printers")

    def cameras(self) -> list[dict[str, Any]]:
        return self._json("/cameras")

    def events(self) -> list[dict[str, Any]]:
        """The hub's last 100 alerts, warnings and errors."""
        return self._json("/events")

    def history(self, monitor_id: str) -> dict[str, Any]:
        """A monitor's risk history, including the ``snaps`` index of saved alert photos."""
        return self._json(f"/monitors/{_seg(monitor_id)}/history")

    def snapshot(self, monitor_id: str, snap_id: str) -> bytes | None:
        """A saved alert photo as JPEG, or None if PrintGuard no longer has it."""
        return self._get(f"/monitors/{_seg(monitor_id)}/snapshots/{_seg(snap_id)}", allow_404=True)

    def frame(self, camera_id: str) -> bytes | None:
        """The camera's freshest frame as JPEG (cropped like the detector sees it), or None."""
        return self._get(f"/cameras/{_seg(camera_id)}/frame", allow_404=True)

    def _json(self, path: str) -> Any:
        body = self._get(path)
        try:
            return json.loads(body or b"null")
        except ValueError as exc:
            raise PrintGuardError(f"PrintGuard sent an unreadable answer for {path}") from exc

    def _get(self, path: str, allow_404: bool = False) -> bytes | None:
        headers = {"Accept": "application/json, image/jpeg"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.base + path, headers=headers)
        try:
            with self._open(request, timeout=self.timeout) as response:
                return response.read(MAX_BODY)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and allow_404:
                return None
            if exc.code in (401, 403):
                raise PrintGuardError(
                    f"PrintGuard refused {path} (HTTP {exc.code}): set a PrintGuard API token with read scope"
                ) from exc
            raise PrintGuardError(f"PrintGuard answered {path} with HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise PrintGuardError(f"cannot reach PrintGuard at {self.base}: {reason}") from exc


def _seg(value: str) -> str:
    return urllib.parse.quote(value, safe="")
