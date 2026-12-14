"""Starts the worker thread and the web UI.

Environment:
  DATA_DIR        folder for config.json, state.json and the check log (default /data)
  PORT            web UI port inside the container (default 8080)
  PRINTGUARD_URL  PrintGuard address used until one is saved in the UI
  CLAUDE_BIN      Claude Code executable (default claude)
  LOG_LEVEL       DEBUG, INFO (default), WARNING or ERROR
"""

from __future__ import annotations

import logging
import os
import signal
import threading

from . import __version__
from .config import Settings
from .previews import Previews
from .store import Store
from .verifier import ClaudeVerifier
from .web import App, make_server
from .worker import Worker


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("printguard-ai-check")
    data_dir = os.environ.get("DATA_DIR", "/data")
    port = int(os.environ.get("PORT", "8080"))

    settings = Settings(os.path.join(data_dir, "config.json"))
    store = Store(data_dir)
    verifier = ClaudeVerifier(binary=os.environ.get("CLAUDE_BIN", "claude"))
    worker = Worker(settings, store, verifier, previews=Previews(data_dir))

    def find_version() -> None:
        worker.claude_version = verifier.version() or ""  # "" tells the UI it was looked for and not found
        log.info("Claude Code: %s", worker.claude_version or "not found")

    stop = threading.Event()
    threading.Thread(target=find_version, name="claude-version", daemon=True).start()
    threading.Thread(target=worker.run_forever, args=(stop,), name="worker", daemon=True).start()

    server = make_server(App(settings, store, worker), "0.0.0.0", port)

    def shut_down(signum: int, _frame: object) -> None:
        log.info("stopping (signal %d)", signum)
        stop.set()
        worker.wake()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    log.info("PrintGuard AI Check %s: web UI on port %d, data in %s", __version__, port, data_dir)
    server.serve_forever()
    server.server_close()


if __name__ == "__main__":
    main()
