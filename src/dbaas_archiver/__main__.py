"""Runs beside every Redis, in the same pod."""

import logging
import os
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from dbaas_archiver import worker
from dbaas_archiver.archiver import Archiver, Source
from dbaas_archiver.server import Server
from dbaas_archiver.store import Store


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    settings = os.environ
    source = Source(
        folder=Path("/data/appendonlydir"),
        archive=settings["ARCHIVE"],
        server=settings["SERVER"],
        has_replicas=settings["HAS_REPLICAS"] == "yes",
        most_held_bytes=int(settings["MOST_HELD_BYTES"]),
    )
    store = Store(settings["SECOND_SITE_URL"], settings["BUCKET"], Path("/second-site"))
    server = Server(Path("/secrets/platform").read_text())
    program = worker.Worker(Archiver(source, server, store, ThreadPoolExecutor(max_workers=1)))
    worker.answer(program.report, int(settings["PORT"]))
    stopping = Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    program.run(stopping)


if __name__ == "__main__":
    main()
