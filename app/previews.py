"""Gets the sliced file of the running print from a Bambu Lab printer and keeps its toolpath.

A Bambu Lab printer keeps the ``.gcode.3mf`` of every print in the root of its
storage, named after the job, and serves it over FTPS (implicit TLS on port
990, user ``bblp``, the printer's access code). This works in cloud mode too.
The file is fetched once per print, its gcode read into a toolpath that is
cached in ``data/models``, and each check draws the toolpath at the reported
progress. Anything that fails leaves the check to go on without a preview.
"""

from __future__ import annotations

import ftplib
import hashlib
import logging
import os
import re
import ssl
import tempfile
import threading
import time
import zipfile
from typing import Any, Callable, Mapping

from .verifier import Photo

log = logging.getLogger(__name__)

try:  # numpy and Pillow are in the image; without them the preview is simply off
    from . import toolpath as tp_mod
except ImportError:  # pragma: no cover
    tp_mod = None

FTP_PORT = 990
FTP_USER = "bblp"
MAX_DOWNLOAD = 512 * 1024 * 1024
RETRY_AFTER_S = 600.0
KEEP_MODELS = 6
PLATE_GCODE_RE = re.compile(r"^Metadata/plate_(\d+)\.gcode$")


class PreviewError(RuntimeError):
    """The sliced file could not be fetched or read."""


def available() -> bool:
    return tp_mod is not None


# FTPS client


class _ImplicitFTPS(ftplib.FTP_TLS):
    """FTP over TLS from the first byte, with data connections reusing the control session.

    Bambu Lab printers require both. ftplib's own transfer helpers end a data
    connection with a TLS shutdown the printer never answers, so transfers here
    read the socket themselves and just close it.
    """

    def __init__(self, timeout: float) -> None:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # the printer's certificate is self-signed; this is a LAN connection
        super().__init__(context=context, timeout=timeout)
        self._sock = None
        self.encoding = "utf-8"

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def read_lines(self, cmd: str) -> list[str]:
        self.sendcmd("TYPE A")
        chunks = []
        conn = self.transfercmd(cmd)
        try:
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                chunks.append(data)
        finally:
            conn.close()
        self.voidresp()
        return [line for line in b"".join(chunks).decode(self.encoding, "replace").splitlines() if line]

    def download(self, name: str, fh, limit: int) -> int:
        self.voidcmd("TYPE I")
        conn = self.transfercmd(f"RETR {name}")
        total = 0
        try:
            while True:
                data = conn.recv(262144)
                if not data:
                    break
                total += len(data)
                if total > limit:
                    raise PreviewError(f"the sliced file is larger than {limit // 1024 // 1024} MB")
                fh.write(data)
        finally:
            conn.close()
        self.voidresp()
        return total


class PrinterFiles:
    """Lists and downloads files on a Bambu Lab printer."""

    def __init__(self, host: str, access_code: str, timeout: float = 20.0) -> None:
        self.host = host
        self.access_code = access_code
        self.timeout = timeout

    def _connect(self) -> _ImplicitFTPS:
        ftps = _ImplicitFTPS(self.timeout)
        try:
            ftps.connect(self.host, FTP_PORT)
            ftps.login(FTP_USER, self.access_code)
            ftps.prot_p()
        except ftplib.error_perm as exc:
            ftps.close()
            raise PreviewError(f"the printer refused the access code ({exc})") from exc
        except (OSError, ftplib.Error, EOFError) as exc:
            ftps.close()
            raise PreviewError(f"cannot reach the printer's files at {self.host}:{FTP_PORT}: {exc}") from exc
        return ftps

    def names(self) -> list[str]:
        ftps = self._connect()
        try:
            return [os.path.basename(n) for n in ftps.read_lines("NLST")]
        except (OSError, ftplib.Error, EOFError) as exc:
            raise PreviewError(f"cannot list the printer's files: {exc}") from exc
        finally:
            ftps.close()

    def newest(self, names: list[str]) -> str | None:
        """The most recently changed sliced file, from MLSD, or None if the printer cannot say."""
        ftps = self._connect()
        try:
            best = None
            for line in ftps.read_lines("MLSD"):
                facts, _, name = line.partition(" ")
                fields = dict(f.split("=", 1) for f in facts.split(";") if "=" in f)
                if name in names and fields.get("modify") and (best is None or fields["modify"] > best[0]):
                    best = (fields["modify"], name)
            return best[1] if best else None
        except (OSError, ftplib.Error, EOFError, ValueError):
            return None
        finally:
            ftps.close()

    def fetch(self, name: str, path: str, limit: int = MAX_DOWNLOAD) -> int:
        ftps = self._connect()
        try:
            with open(path, "wb") as fh:
                return ftps.download(name, fh, limit)
        except (OSError, ftplib.Error, EOFError) as exc:
            raise PreviewError(f"cannot download {name!r} from the printer: {exc}") from exc
        finally:
            ftps.close()


def pick_file(names: list[str], job: str) -> str | None:
    """Finds the sliced file of a job among the printer's files."""
    sliced = [n for n in names if n.lower().endswith(".3mf")]
    job = (job or "").strip()
    if not job:
        return None
    base = os.path.basename(job)
    for candidate in (f"{job}.gcode.3mf", job, f"{base}.gcode.3mf", base, f"{job}.3mf"):
        if candidate in sliced:
            return candidate
    stem = job.rstrip(". ")
    if job.endswith("...") and stem:
        matches = [n for n in sliced if n.startswith(stem)]
        if len(matches) == 1:
            return matches[0]
    return None


def read_sliced_file(path: str) -> tuple["tp_mod.Toolpath", bytes | None]:
    """Reads the toolpath and the slicer's plate picture out of a .gcode.3mf."""
    try:
        with zipfile.ZipFile(path) as archive:
            plates = sorted(
                (int(m.group(1)), n) for n in archive.namelist() if (m := PLATE_GCODE_RE.match(n))
            )
            if not plates:
                raise PreviewError("the file holds no sliced plate (Metadata/plate_N.gcode)")
            number, gcode_name = plates[0]
            with archive.open(gcode_name) as fh:
                toolpath = tp_mod.parse_gcode(fh)
            picture = None
            picture_name = f"Metadata/plate_{number}.png"
            if picture_name in archive.namelist():
                picture = tp_mod.thumbnail_jpeg(archive.read(picture_name))
            return toolpath, picture
    except zipfile.BadZipFile as exc:
        raise PreviewError("the sliced file is not a valid 3mf") from exc


# Cache and background work


class Previews:
    """Fetches each print's sliced file once and draws it for checks."""

    def __init__(self, data_dir: str, make_files: Callable[[str, str], Any] | None = None, clock: Callable[[], float] = time.time) -> None:
        self.dir = os.path.join(data_dir, "models")
        os.makedirs(self.dir, exist_ok=True)
        self._make_files = make_files or (lambda host, code: PrinterFiles(host, code))
        self._clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._loaded: dict[str, tuple[Any, bytes | None]] = {}
        self._threads: dict[str, threading.Thread] = {}

    @staticmethod
    def key(printer_id: str, job: str) -> str:
        return hashlib.sha1(f"{printer_id}\n{job}".encode()).hexdigest()[:20]

    def status(self, printer_id: str) -> dict[str, Any] | None:
        with self._lock:
            state = self._state.get(printer_id)
            return dict(state) if state else None

    def prefetch(self, printer_id: str, host: str, job: str, code: str) -> None:
        """Starts fetching a job's sliced file in the background unless it is cached, running or recently failed."""
        if not available() or not (host and job and code):
            return
        key = self.key(printer_id, job)
        with self._lock:
            state = self._state.get(printer_id)
            if state and state.get("key") == key:
                if state["state"] in ("ready", "fetching"):
                    return
                if state["state"] == "error" and self._clock() - state.get("at", 0) < RETRY_AFTER_S:
                    return
            self._state[printer_id] = {"key": key, "job": job, "state": "fetching", "at": self._clock(), "error": None}
            thread = threading.Thread(target=self._fetch, args=(printer_id, host, job, code, key), daemon=True, name=f"preview-{printer_id}")
            self._threads[key] = thread
        thread.start()

    def photos(
        self, printer_id: str, host: str, job: str, code: str, progress: float | None,
        camera=None, crop: tuple[float, float, float, float] | None = None, reference: bytes | None = None,
        wait_s: float = 90.0,
    ) -> list[Photo]:
        """The preview pictures for a check, fetching the file first if needed; empty when there is none."""
        if not available() or not (host and job and code) or progress is None:
            return []
        key = self.key(printer_id, job)
        self.prefetch(printer_id, host, job, code)
        thread = self._threads.get(key)
        if thread is not None:
            thread.join(wait_s)
        loaded = self._get(key)
        if loaded is None:
            return []
        toolpath, picture = loaded
        try:
            crop = crop or (0.0, 0.0, 1.0, 1.0)
            sheet = tp_mod.render(toolpath, progress, camera=camera, crop=crop, full_aspect=_full_aspect(reference, crop))
        except Exception as exc:  # a drawing bug must not stop the check
            log.exception("drawing the preview failed")
            self._set(printer_id, key, job, "error", f"drawing failed: {exc}")
            return []
        supports = " Supports are drawn in orange." if toolpath.has_support() else " This print has no supports."
        photos = [
            Photo(
                "expected",
                sheet,
                f"a drawing made from the sliced print file of what should be on the plate at {progress:.0f}%, "
                f"from two viewpoints.{supports} It is a computer drawing, not a photo: colours are not the filament's.",
            )
        ]
        if picture:
            photos.append(Photo("finished", picture, "the slicer's picture of the finished parts on the plate (without supports)"))
        return photos

    def _get(self, key: str):
        with self._lock:
            if key in self._loaded:
                return self._loaded[key]
        path = os.path.join(self.dir, f"{key}.npz")
        if not os.path.exists(path):
            return None
        picture_path = os.path.join(self.dir, f"{key}-finished.jpg")
        toolpath = tp_mod.Toolpath.load(path)
        picture = open(picture_path, "rb").read() if os.path.exists(picture_path) else None
        with self._lock:
            self._loaded = {key: (toolpath, picture)}
        return toolpath, picture

    def _set(self, printer_id: str, key: str, job: str, state: str, error: str | None = None, **extra: Any) -> None:
        with self._lock:
            self._state[printer_id] = {"key": key, "job": job, "state": state, "at": self._clock(), "error": error, **extra}

    def _fetch(self, printer_id: str, host: str, job: str, code: str, key: str) -> None:
        started = time.monotonic()
        try:
            path = os.path.join(self.dir, f"{key}.npz")
            if os.path.exists(path):
                toolpath = tp_mod.Toolpath.load(path)
            else:
                files = self._make_files(host, code)
                names = files.names()
                name = pick_file(names, job) or files.newest([n for n in names if n.lower().endswith(".3mf")])
                if not name:
                    raise PreviewError(f"no sliced file on the printer matches the job {job!r}")
                fd, tmp = tempfile.mkstemp(prefix=".download-", suffix=".3mf", dir=self.dir)
                os.close(fd)
                try:
                    size = files.fetch(name, tmp)
                    toolpath, picture = read_sliced_file(tmp)
                finally:
                    os.unlink(tmp)
                toolpath.save(path)
                if picture:
                    with open(os.path.join(self.dir, f"{key}-finished.jpg"), "wb") as fh:
                        fh.write(picture)
                log.info("preview of %r ready: %s, %d moves, %.0f s", job, f"{size / 1e6:.1f} MB", len(toolpath), time.monotonic() - started)
                self._prune(keep=key)
            self._set(printer_id, key, job, "ready", moves=len(toolpath), supports=toolpath.has_support(), height=round(toolpath.height, 1))
        except PreviewError as exc:
            log.warning("no preview for %r: %s", job, exc)
            self._set(printer_id, key, job, "error", str(exc))
        except Exception as exc:
            log.exception("preview of %r failed", job)
            self._set(printer_id, key, job, "error", f"reading the sliced file failed: {exc}")
        finally:
            with self._lock:
                self._threads.pop(key, None)

    def _prune(self, keep: str) -> None:
        models = sorted(
            (os.path.getmtime(os.path.join(self.dir, n)), n[:-4]) for n in os.listdir(self.dir) if n.endswith(".npz")
        )
        for _, key in models[:-KEEP_MODELS]:
            if key == keep:
                continue
            for name in (f"{key}.npz", f"{key}-finished.jpg"):
                try:
                    os.unlink(os.path.join(self.dir, name))
                except FileNotFoundError:
                    pass


def _full_aspect(reference: bytes | None, crop: tuple[float, float, float, float]) -> float:
    """Width over height of the camera's whole frame, from a cropped photo and the crop."""
    if reference:
        try:
            from PIL import Image
            import io

            width, height = Image.open(io.BytesIO(reference)).size
            if width and height and crop[2] > 0 and crop[3] > 0:
                return (width / crop[2]) / (height / crop[3])
        except Exception:
            pass
    return 16 / 9


def printer_host(printer: Mapping[str, Any] | None) -> str | None:
    """The address of a Bambu Lab printer as PrintGuard knows it, or None for any other printer."""
    if not printer or printer.get("provider") != "bambu":
        return None
    config = printer.get("config") if isinstance(printer.get("config"), dict) else {}
    host = config.get("host")
    return host if isinstance(host, str) and host else None
