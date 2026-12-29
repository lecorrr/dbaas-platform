"""One base and the log since then, on their way to the second site."""

import gzip
from collections.abc import Mapping
from concurrent.futures import Executor, Future
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import BinaryIO, Protocol

from dbaas_archiver import aof
from dbaas_archiver.layout import Folder

# How much of the log is in memory at once.
PIECE_BYTES = 4 * 1024 * 1024
# When nobody writes, an empty piece says how far the log reaches: one just after the last write, and then one from time
# to time.
_JUST_AFTER = timedelta(seconds=1)
_SILENCE = timedelta(seconds=30)


class Store(Protocol):
    def put(self, name: str, content: bytes | BinaryIO, notes: Mapping[str, str]) -> None:
        """Raises StoreError. The same name can be sent again then."""


@dataclass(frozen=True)
class _Piece:
    name: str
    content: bytes
    last: datetime | None


class Session:
    def __init__(self, files: aof.Files, folder: Folder, primary_since: datetime, notes: Mapping[str, str]) -> None:
        self._base, *log = aof.open_all(files.folder, [files.base, *files.log.values()])
        self._log = aof.Log(files, log)
        self._folder = folder
        self._notes = notes
        self._base_on_its_way: Future[None] | None = None
        self._read_bytes = 0
        self._next_is_due = _JUST_AFTER
        self._unsent: _Piece | None = None
        self.base = files.base
        # What a replica writes into its log has the time at which it arrived there, and that can be much later. When it
        # becomes the primary, all of that is in the past.
        self.first = max(aof.created(self._base), primary_since)
        # With the base every second from the first to this one can be restored. None if there is no such second yet.
        self.last: datetime | None = None
        self.has_base = False
        self.has_more = True

    @property
    def name(self) -> str:
        return self._folder.session

    @property
    def held_bytes(self) -> int:
        return self._log.held_bytes + (0 if self.has_base else aof.held_bytes(self._base))

    @property
    def follows_another(self) -> bool:
        """Whether its base stands for a part of the log of an earlier session."""
        return bool(self._notes)

    def follow(self, files: aof.Files) -> None:
        self._log.follow(files)

    def position(self, files: aof.Files) -> int:
        """How many bytes of this log lead to that base."""
        return self._log.position(min(files.log))

    def send_base(self, store: Store, executor: Executor) -> None:
        """Begins with it, or looks whether it has arrived. The log does not wait for it."""
        if self.has_base:
            return
        if self._base_on_its_way is None:
            self._base.seek(0)
            name = self._folder.base(self.first)
            self._base_on_its_way = executor.submit(store.put, name, self._base, self._notes)
        if self._base_on_its_way.done():
            sent, self._base_on_its_way = self._base_on_its_way, None
            sent.result()
            self._base.close()
            self.has_base = True

    def send_log(self, store: Store, confirmed_until: datetime | None) -> None:
        """One piece of it, if there is something new. After an error the next call sends the same piece again."""
        self._unsent = self._unsent or self._next_piece(confirmed_until)
        if self._unsent:
            store.put(self._unsent.name, self._unsent.content, {})
            self.last = self._unsent.last or self.last
            self._unsent = None

    def _next_piece(self, confirmed_until: datetime | None) -> _Piece | None:
        content = self._log.read(PIECE_BYTES)
        self.has_more = len(content) == PIECE_BYTES
        last = None
        if confirmed_until and confirmed_until >= self.first and not self.has_more:
            last = max(confirmed_until, self.last or self.first)
        if not content and not (last and (self.last is None or last - self.last >= self._next_is_due)):
            return None
        self._next_is_due = _JUST_AFTER if content else _SILENCE
        start, self._read_bytes = self._read_bytes, self._read_bytes + len(content)
        return _Piece(self._folder.piece(start, self._read_bytes, last), gzip.compress(content, compresslevel=1), last)

    def close(self) -> None:
        self._log.close()
        if self._base_on_its_way:
            self._base_on_its_way.add_done_callback(lambda _: self._base.close())
        else:
            self._base.close()
