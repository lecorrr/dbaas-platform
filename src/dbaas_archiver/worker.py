"""One round after the other until it is time to stop, and a report for whoever asks."""

import json
import logging
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread
from typing import Any

from dbaas_archiver.archiver import Archiver
from dbaas_archiver.store import StoreError

log = logging.getLogger("dbaas.archiver")

_EVERY_SECONDS = 1.0
# While Redis is ending. It waits for its replicas first.
_AT_THE_END_SECONDS = 0.2
# Every call has an end, so a round never takes as long as this.
_STUCK_SECONDS = 120


class Worker:
    def __init__(self, archiver: Archiver) -> None:
        self._archiver = archiver
        self._message = ""
        self._last_round = time.monotonic()

    def run(self, stopping: Event) -> None:
        """When it is told to stop, it sends what Redis writes until it has ended, too."""
        while True:
            message = self._round()
            if message and message != self._message:
                log.warning("%s", message)
            self._message, self._last_round = message, time.monotonic()
            if stopping.is_set():
                if message or self._archiver.is_done:
                    return
                time.sleep(_AT_THE_END_SECONDS)
            elif message or not self._archiver.has_more:
                stopping.wait(_EVERY_SECONDS)

    def _round(self) -> str:
        """What went wrong, or nothing."""
        try:
            self._archiver.round()
        except StoreError as error:
            return str(error)
        except Exception as error:
            log.exception("a round has failed")
            self._archiver.end("a round has failed")
            return f"{type(error).__name__}: {error}"
        return ""

    def report(self) -> bytes | None:
        """`src/dbaas/core/redis_log.py` reads it, and a test compares the two. None when a round does not end."""
        if time.monotonic() - self._last_round > _STUCK_SECONDS:
            return None
        sessions = [
            {"name": each.session, "from": each.first.isoformat(), "until": each.last.isoformat()}
            for each in self._archiver.delivered
        ]
        report = {"sessions": sessions, "comparable": self._archiver.comparable, "message": self._message}
        return json.dumps(report).encode()


def answer(report: Callable[[], bytes | None], port: int) -> HTTPServer:
    """In a thread of its own. When there is no report, Kubernetes starts this program anew."""

    class Handler(BaseHTTPRequestHandler):
        # One is served after the other, so nobody may take long.
        timeout = 1

        def do_GET(self) -> None:
            content = report()
            self.send_response(503 if content is None else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(content or b"")

        def log_message(self, format: str, *args: Any) -> None:
            """Nothing. Kubernetes asks every few seconds."""

    server = HTTPServer(("", port), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server
