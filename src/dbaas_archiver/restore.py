"""Fetches what the first server of a restored Redis begins with: a base, and the log up to the wanted second.

It runs before Redis, whenever a pod of such a database starts, and finds nothing to do except the first time.
`src/dbaas/pod/redis.sh` then cuts the log at that second, and puts the files where Redis looks for them.
"""

import gzip
import io
import logging
import os
import re
import shutil
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from itertools import batched
from pathlib import Path
from typing import BinaryIO, Protocol

from dbaas_archiver import layout
from dbaas_archiver.aof import MANIFEST
from dbaas_archiver.layout import Piece
from dbaas_archiver.store import Store, StoreError

log = logging.getLogger("dbaas.restore")

# Kubernetes shows what stands in there to whoever asks why the pod does not start.
TERMINATION_LOG = Path("/dev/termination-log")
_BASE, _LOG = "appendonly.aof.1.base.rdb", "appendonly.aof.1.incr.aof"
# So many pieces of the log are fetched at the same time, and are in memory at once.
_AT_ONCE = 10
# Every file of the log begins with the second of its first write.
_FIRST_SECOND = re.compile(rb"#TS:(\d+)\r?\n")


class NothingThereError(Exception):
    """The second site has nothing that leads to that moment."""


class Source(Protocol):
    def names(self, folder: str) -> list[str]: ...
    def fetch(self, name: str, into: BinaryIO) -> None: ...


def is_needed(server: str, data: Path, platform: Path) -> bool:
    """The other servers copy from the first one. And once it is a database, it goes on with what it has."""
    there = (data / "appendonlydir", data / "restored", platform / "initialised")
    return server.endswith("-0") and not any(path.exists() for path in there)


def fetch(source: Source, archive: str, moment: datetime | None, data: Path) -> None:
    """Everything until the end of this second, and what was written soon after. Without a moment, all that there is.

    It can be killed anywhere. The files have their final place only when all of them are complete.
    """
    session = layout.leading_to(layout.sessions(source.names(archive)), moment)
    if session is None:
        raise NothingThereError(
            f"the second site has nothing of {archive}" + (f" for {moment:%Y-%m-%dT%H:%M:%SZ}" if moment else "")
        )
    log.info("%s: %s, and %d pieces of the log", session.name, session.base, len(session.pieces))
    unfinished = data / "restoring"
    if unfinished.exists():
        shutil.rmtree(unfinished)
    unfinished.mkdir()
    with (unfinished / _BASE).open("wb") as base:
        source.fetch(session.base, base)
    with (unfinished / _LOG).open("wb") as log_file:
        _fetch_log(source, session.pieces, moment, log_file)
    (unfinished / MANIFEST).write_text(f"file {_BASE} seq 1 type b\nfile {_LOG} seq 1 type i\n")
    if moment:
        (unfinished / "until").write_text(f"{int(moment.timestamp())}\n")
    # Without this a power cut can leave the names, and empty files behind them.
    for path in (*unfinished.iterdir(), unfinished):
        _write_to_disk(path)
    unfinished.rename(data / "restored")
    _write_to_disk(data)


def _fetch_log(source: Source, pieces: Sequence[Piece], moment: datetime | None, file: BinaryIO) -> None:
    with ThreadPoolExecutor(_AT_ONCE) as threads:
        for some in batched(pieces, _AT_ONCE, strict=False):
            for content in threads.map(partial(_content, source), some):
                if moment and not file.tell() and _begins_after(content, moment):
                    # Nobody has written between the base and that second.
                    return
                file.write(content)


def _content(source: Source, piece: Piece) -> bytes:
    compressed = io.BytesIO()
    source.fetch(piece.name, compressed)
    content = gzip.decompress(compressed.getvalue())
    if len(content) != piece.end - piece.start:
        raise StoreError(f"{piece.name}: {len(content)} bytes, and its name says something else")
    return content


def _begins_after(content: bytes, moment: datetime) -> bool:
    found = _FIRST_SECOND.match(content)
    return found is not None and int(found[1]) > moment.timestamp()


def _write_to_disk(path: Path) -> None:
    opened = os.open(path, os.O_RDONLY)
    try:
        os.fsync(opened)
    finally:
        os.close(opened)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    settings, data = os.environ, Path("/data")
    if not is_needed(settings["SERVER"], data, Path("/platform")):
        return
    moment = datetime.fromisoformat(settings["RESTORE_UNTIL"]) if "RESTORE_UNTIL" in settings else None
    # Whoever restores a day can bridge some seconds without the second site. After that Kubernetes starts this again.
    store = Store(settings["SECOND_SITE_URL"], settings["BUCKET"], Path("/second-site"), tries=5)
    try:
        fetch(store, settings["RESTORE_FROM"], moment, data)
    except (StoreError, NothingThereError, OSError) as error:
        TERMINATION_LOG.write_text(str(error))
        sys.exit(str(error))


if __name__ == "__main__":
    main()
