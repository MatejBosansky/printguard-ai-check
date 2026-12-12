"""Pushbullet notifications, with the photo attached as a file push."""

from __future__ import annotations

import json
import secrets
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping

API = "https://api.pushbullet.com/v2"


class NotifyError(RuntimeError):
    """Pushbullet refused or could not be reached."""


class Pushbullet:
    def __init__(self, token: str, opener: Callable[..., Any] | None = None, timeout: float = 20.0) -> None:
        self.token = token
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen

    def note(self, title: str, body: str) -> None:
        self._api("/pushes", {"type": "note", "title": title, "body": body})

    def photo(self, title: str, body: str, jpeg: bytes, file_name: str = "print.jpg") -> None:
        """Uploads the photo and pushes it with the text."""
        upload = self._api("/upload-request", {"file_name": file_name, "file_type": "image/jpeg"})
        try:
            upload_url, file_url = upload["upload_url"], upload["file_url"]
        except (KeyError, TypeError) as exc:
            raise NotifyError("Pushbullet did not return an upload address") from exc
        fields = upload.get("data") if isinstance(upload.get("data"), dict) else {}
        body_bytes, content_type = _multipart(fields, file_name, jpeg)
        request = urllib.request.Request(upload_url, data=body_bytes, headers={"Content-Type": content_type}, method="POST")
        self._send(request)
        self._api(
            "/pushes",
            {
                "type": "file",
                "title": title,
                "body": body,
                "file_name": file_name,
                "file_type": "image/jpeg",
                "file_url": file_url,
            },
        )

    def _api(self, path: str, payload: Mapping[str, Any]) -> Any:
        request = urllib.request.Request(
            API + path,
            data=json.dumps(payload).encode(),
            headers={"Access-Token": self.token, "Content-Type": "application/json"},
            method="POST",
        )
        raw = self._send(request)
        try:
            return json.loads(raw or b"{}")
        except ValueError as exc:
            raise NotifyError(f"Pushbullet sent an unreadable answer to {path}") from exc

    def _send(self, request: urllib.request.Request) -> bytes:
        try:
            with self._open(request, timeout=self.timeout) as response:
                return response.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            hint = " (check the access token)" if exc.code in (401, 403) else ""
            raise NotifyError(f"Pushbullet answered HTTP {exc.code}{hint}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise NotifyError(f"cannot reach Pushbullet: {getattr(exc, 'reason', exc)}") from exc


def _multipart(fields: Mapping[str, Any], file_name: str, data: bytes) -> tuple[bytes, str]:
    boundary = "----pgaicheck" + secrets.token_hex(12)
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{file_name}"\r\n'
            "Content-Type: image/jpeg\r\n\r\n"
        ).encode()
        + data
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"
