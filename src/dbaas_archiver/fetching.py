"""Makes files that Redis can begin with out of what lies at the second site."""

import gzip
import io
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from itertools import batched
from pathlib import Path
from typing import BinaryIO, Protocol

from dbaas_archiver.aof import MANIFEST
from dbaas_archiver.layout import Piece, Session
from dbaas_archiver.store import StoreError

BASE, LOG = "appendonly.aof.1.base.rdb", "appendonly.aof.1.incr.aof"
# So many pieces of the log are fetched at the same time, and are in memory at once.
_AT_ONCE = 10
# Every file of the log begins with the second of its first write.
_FIRST_SECOND = re.compile(rb"#TS:(\d+)\r?\n")


class NothingThereError(Exception):
    """The second site has nothing that leads there."""


class Source(Protocol):
    def names(self, folder: str) -> list[str]: ...
    def fetch(self, name: str, into: BinaryIO) -> Mapping[str, str]: ...


def fetch_files(source: Source, session: Session, folder: Path, moment: datetime | None = None) -> Mapping[str, str]:
    """Puts the base and the log into a new folder, and returns the notes that were left with the base.

    The log has what was written until the end of that second, and soon after.
    """
    folder.mkdir()
    with (folder / BASE).open("wb") as base:
        notes = source.fetch(session.base, base)
    with (folder / LOG).open("w+b") as log:
        _fetch_log(source, session.pieces, moment, log)
        _drop_half_a_time(log)
    (folder / MANIFEST).write_text(f"file {BASE} seq 1 type b\nfile {LOG} seq 1 type i\n")
    return notes


def _fetch_log(source: Source, pieces: Sequence[Piece], moment: datetime | None, file: BinaryIO) -> None:
    with ThreadPoolExecutor(_AT_ONCE) as threads:
        for some in batched(pieces, _AT_ONCE, strict=False):
            for content in threads.map(partial(_content, source), some):
                if moment and not file.tell() and _begins_after(content, moment):
                    # Nobody has written between the base and that second.
                    return
                file.write(content)


def _drop_half_a_time(log: BinaryIO) -> None:
    """The last piece may end anywhere. A write that is cut off is noticed by Redis' own tool, but a time is not.

    Redis would append the next write to that line, and could not read its log any more after that.
    """
    size = log.tell()
    log.seek(max(0, size - 32))
    last_line = log.read().rpartition(b"\n")[-1]
    if last_line.startswith(b"#"):
        log.truncate(size - len(last_line))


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
