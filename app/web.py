"""The web UI and its JSON API.

There is no login, like PrintGuard itself: keep the port on the LAN. Requests
that change something must be JSON and, when the browser sends an Origin, come
from this same host, so another website cannot drive the API from your browser.
"""

from __future__ import annotations

import json
import logging
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .config import Settings
from .notifier import NotifyError
from .printguard import PrintGuardError
from .store import Store
from .worker import Worker

log = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
STATIC_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
STATIC_NAME_RE = re.compile(r"^[a-z0-9_\-]+\.(html|js|css|svg)$")
IMAGE_RE = re.compile(r"^/api/checks/([^/]+)/([a-z]+)\.jpg$")
MAX_BODY = 64 * 1024


class App:
    """Everything a request handler needs."""

    def __init__(self, settings: Settings, store: Store, worker: Worker) -> None:
        self.settings = settings
        self.store = store
        self.worker = worker


def make_server(app: App, host: str, port: int) -> ThreadingHTTPServer:
    handler = type("Handler", (Handler,), {"app": app})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "PrintGuardAICheck/" + __version__

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s - %s", self.address_string(), fmt % args)

    # Routing

    def do_GET(self) -> None:
        path, query = self._path()
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/api/health":
            return self._json({"ok": True, "version": __version__})
        if path == "/api/status":
            status = self.app.worker.status()
            status["version"] = __version__
            return self._json(status)
        if path == "/api/settings":
            return self._json(self.app.settings.public())
        if path == "/api/checks":
            try:
                limit = min(max(int(query.get("limit", ["50"])[0]), 1), 500)
            except ValueError:
                limit = 50
            return self._json(self.app.store.recent_checks(limit))
        match = IMAGE_RE.match(path)
        if match:
            return self._image(*match.groups())
        self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_PUT(self) -> None:
        if not self._allowed():
            return
        path, _ = self._path()
        if path == "/api/settings":
            return self._run(lambda body: self._saved(self.app.settings.update(body)))
        self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self) -> None:
        if not self._allowed():
            return
        path, _ = self._path()
        if path == "/api/poll":
            self.app.worker.wake()
            return self._run(lambda body: {"ok": True})
        if path == "/api/test/notify":
            return self._run(lambda body: (self.app.worker.test_notify(), {"ok": True})[1])
        if path == "/api/test/ai":
            return self._run(lambda body: self.app.worker.test_ai(_monitor_id(body)))
        self._error(HTTPStatus.NOT_FOUND, "not found")

    # Helpers

    def _saved(self, public: dict[str, Any]) -> dict[str, Any]:
        self.app.worker.wake()
        return public

    def _path(self) -> tuple[str, dict[str, list[str]]]:
        parts = urlsplit(self.path)
        return parts.path, parse_qs(parts.query)

    def _allowed(self) -> bool:
        """Refuses cross-site requests: JSON only, and an Origin (if any) must be this host."""
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if origin and origin not in (f"http://{host}", f"https://{host}"):
            self._error(HTTPStatus.FORBIDDEN, "cross-site request refused")
            return False
        if not (self.headers.get("Content-Type", "").split(";")[0].strip() == "application/json"):
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send JSON with Content-Type: application/json")
            return False
        return True

    def _run(self, action) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "bad Content-Length")
        if length > MAX_BODY:
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request too large")
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            return self._error(HTTPStatus.BAD_REQUEST, "the body is not valid JSON")
        try:
            result = action(body)
        except ValueError as exc:
            return self._error(HTTPStatus.BAD_REQUEST, str(exc))
        except (PrintGuardError, NotifyError) as exc:
            return self._error(HTTPStatus.BAD_GATEWAY, str(exc))
        except Exception:
            log.exception("request failed: %s %s", self.command, self.path)
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal error, see the container log")
        self._json(result)

    def _static(self, name: str) -> None:
        if not STATIC_NAME_RE.match(name):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        path = os.path.join(STATIC_DIR, name)
        if not os.path.isfile(path):
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        with open(path, "rb") as fh:
            data = fh.read()
        self._send(HTTPStatus.OK, data, STATIC_TYPES[os.path.splitext(name)[1]], cache="no-cache")

    def _image(self, check_id: str, name: str) -> None:
        path = self.app.store.image_path(check_id, name)
        if path is None:
            return self._error(HTTPStatus.NOT_FOUND, "no such photo")
        with open(path, "rb") as fh:
            data = fh.read()
        self._send(HTTPStatus.OK, data, "image/jpeg", cache="private, max-age=86400, immutable")

    def _json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(status, json.dumps(data).encode(), "application/json", cache="no-store")

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json({"error": message}, status)

    def _send(self, status: HTTPStatus, data: bytes, content_type: str, cache: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


def _monitor_id(body: Any) -> str:
    monitor_id = body.get("monitor_id") if isinstance(body, dict) else None
    if not isinstance(monitor_id, str) or not monitor_id:
        raise ValueError("monitor_id is required")
    return monitor_id
