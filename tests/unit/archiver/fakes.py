"""A Redis that only writes files, and a second site that only keeps them."""

import gzip
import re
from collections.abc import Callable, Mapping
from concurrent.futures import Executor, Future
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, Self

from dbaas_archiver import layout
from dbaas_archiver.archiver import Archiver, Source
from dbaas_archiver.server import State
from dbaas_archiver.store import StoreError

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)
SECOND = timedelta(seconds=1)
ARCHIVE, SERVER = "carts-0a1b2c3d", "carts-1"


class NeverEndsError(BaseException):
    """Not an Exception, because the program that is tested goes on after one."""


@dataclass
class FakeRedis:
    """Its data are the numbers of the writes that it has got. It writes the files in the order in which Redis does."""

    folder: Path
    now: datetime = NOON
    state: State = field(default_factory=lambda: State("run-1", True, 0, has_files=True, can_write=True))
    answers: bool = True
    rewrites: int = 0
    # What happens just before it is asked the next times.
    script: list[Callable[[], None]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # When each write was confirmed.
        self.confirmed: list[datetime] = []
        self._looks = 0
        self._base, self._log = 1, [1]
        self._writes_to, self._unwritten = self._name(1), b""
        self._stamped: datetime | None = None
        self._write_base(0)
        self._append(b"")
        self._write_manifest()

    def look(self) -> State | None:
        self._looks += 1
        if self._looks > 1000:
            raise NeverEndsError
        if self.script:
            self.script.pop(0)()
        return self.state if self.answers else None

    def rewrite_log(self) -> None:
        self.rewrites += 1

    def write(self, times: int = 1) -> None:
        for _ in range(times):
            if self._unwritten:
                # It refuses them.
                return
            self.confirmed.append(self.now)
            if self._stamped is None or int(self.now.timestamp()) > int(self._stamped.timestamp()):
                self._append(f"#TS:{int(self.now.timestamp())}\n".encode())
                self._stamped = self.now
            self._append(f"{len(self.confirmed)}\n".encode())

    def fill_disk(self) -> None:
        """It notices with the next write, which it confirms all the same, and keeps in its memory."""
        self.state = replace(self.state, can_write=False)
        self.write()

    def make_room(self) -> None:
        self.state = replace(self.state, can_write=True)
        self._append(b"")

    def begin_rewrite(self) -> None:
        self._log.append(self._log[-1] + 1)
        self._begin_file(self._name(self._log[-1]))
        self._write_manifest()

    def take_over_too_early(self) -> None:
        """Another one was the primary, and this one has got everything from it, but only into its memory.

        Until its first rewrite has ended, its files are those from before.
        """
        self.restart()
        self.confirmed.append(self.now)
        self._begin_file("temp-appendonly.aof.incr")

    def finish_rewrite(self) -> None:
        if self._writes_to != self._name(self._log[-1]):
            self._log.append(self._log[-1] + 1)
            (self.folder / self._writes_to).rename(self.folder / self._name(self._log[-1]))
            self._writes_to = self._name(self._log[-1])
        self.state = replace(self.state, has_files=True)
        old = [self._name_of_base(), *(self._name(number) for number in self._log[:-1])]
        self._base += 1
        self._write_base(self._snapshot[1], self._snapshot[0])
        self._log = self._log[-1:]
        self._write_manifest()
        for name in old:
            (self.folder / name).unlink()

    def rewrite(self) -> None:
        self.begin_rewrite()
        self.finish_rewrite()

    def restart(self) -> None:
        self.state = replace(self.state, run=self.state.run + "+")

    def become_replica(self) -> None:
        self.state = replace(self.state, is_primary=False)

    def _name_of_base(self) -> str:
        return f"appendonly.aof.{self._base}.base.rdb"

    def _name(self, number: int) -> str:
        return f"appendonly.aof.{number}.incr.aof"

    def _write_base(self, writes: int, created: datetime | None = None) -> None:
        self.folder.mkdir(exist_ok=True)
        (self.folder / self._name_of_base()).write_bytes(snapshot(created or self.now, writes))

    def _begin_file(self, name: str) -> None:
        self.state = replace(self.state, has_files=False)
        self._snapshot = (self.now, len(self.confirmed))
        self._writes_to, self._stamped = name, None
        self._append(b"")

    def _append(self, content: bytes) -> None:
        self._unwritten += content
        if self.state.can_write:
            with (self.folder / self._writes_to).open("ab") as file:
                file.write(self._unwritten)
            self._unwritten = b""

    def _write_manifest(self) -> None:
        lines = [f"file {self._name_of_base()} seq {self._base} type b"]
        lines += [f"file {self._name(number)} seq {number} type i startoffset 4711" for number in self._log]
        new = self.folder / "temp-appendonly.aof.manifest"
        new.write_text("".join(f"{line}\n" for line in lines))
        new.rename(self.folder / "appendonly.aof.manifest")


def snapshot(created: datetime, writes: int) -> bytes:
    """It begins like one of Redis 8.12."""
    second = int(created.timestamp()).to_bytes(4, "little")
    return b"REDIS0017\xfa\x09redis-ver\x068.12.2\xfa\x0aredis-bits\xc0@\xfa\x05ctime\xc2" + second + b"\n%d" % writes


@dataclass
class FakeStore:
    """`tests/lab/test_second_site.py` looks whether the real one keeps the first content of a name, too."""

    is_away: bool = False
    # It keeps what it gets, and nobody hears of it.
    is_silent: bool = False

    def __post_init__(self) -> None:
        self.contents: dict[str, bytes] = {}
        self.notes: dict[str, Mapping[str, str]] = {}

    def put(self, name: str, content: bytes | BinaryIO, notes: Mapping[str, str]) -> None:
        if self.is_away:
            raise StoreError(f"{name}: nobody there")
        self.contents.setdefault(name, content if isinstance(content, bytes) else content.read())
        self.notes.setdefault(name, dict(notes))
        if self.is_silent:
            raise StoreError(f"{name}: no answer")

    def names(self, folder: str) -> list[str]:
        return sorted(name for name in self.contents if name.startswith(f"{folder}/"))

    def fetch(self, name: str, into: BinaryIO) -> Mapping[str, str]:
        if self.is_away:
            raise StoreError(f"{name}: nobody there")
        into.write(self.contents[name])
        return self.notes.get(name, {})

    def files(self, kind: str) -> list[str]:
        return [name.rpartition("/")[-1] for name in self.contents if name.rpartition("/")[-1].startswith(kind)]

    def restored(self, moment: datetime | None) -> int | None:
        """How many writes there are after a restore to the end of that second. None if it cannot be restored."""
        session = layout.leading_to(layout.sessions(self.contents), moment)
        if session is None:
            return None
        log = b"".join(gzip.decompress(self.contents[piece.name]) for piece in session.pieces)
        return replayed(self.contents[session.base], log, moment)


def replayed(base: bytes, log: bytes, moment: datetime | None) -> int:
    writes = int(base.rpartition(b"\n")[-1])
    for line in log.decode().splitlines():
        if stamp := re.fullmatch(r"#TS:(\d+)", line):
            if moment and int(stamp[1]) > int(moment.timestamp()):
                break
        else:
            assert int(line) == writes + 1, "the log does not go on where the base ends"
            writes += 1
    return writes


class Later(Executor):
    """Does what it was told when somebody says so."""

    def __init__(self) -> None:
        self._waiting: list[tuple[Future[Any], Callable[[], Any]]] = []

    def submit(self, work: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        self._waiting.append((future, partial(work, *args, **kwargs)))
        return future

    def work(self) -> None:
        for future, work in self._waiting:
            try:
                future.set_result(work())
            except StoreError as error:
                future.set_exception(error)
        self._waiting = []


class Pod:
    """Redis, the program that is tested, and the time that passes for both."""

    def __init__(self, folder: Path, *, has_replicas: bool = True, most_held_bytes: int = 1000) -> None:
        self.redis = FakeRedis(folder / "appendonlydir")
        self.store = FakeStore()
        self.uploads = Later()
        self.is_rewriting = False
        self._source = Source(self.redis.folder, ARCHIVE, SERVER, has_replicas, most_held_bytes)
        self.archiver = self._new_archiver()

    def _new_archiver(self) -> Archiver:
        return Archiver(self._source, self.redis, self.store, self.uploads, lambda: self.redis.now)

    def restart_archiver(self) -> None:
        self.close()
        self.archiver = self._new_archiver()

    def close(self) -> None:
        self.archiver.end("its process has ended")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        """Whatever has happened, no file stays open."""
        self.close()
        self.uploads.work()

    def round(self, *, seconds: float = 5) -> None:
        """Time passes, one round goes by, and a base that is on its way arrives."""
        self.redis.now += timedelta(seconds=seconds)
        self.archiver.round()
        self.uploads.work()


def writes_until(pod: Pod, moment: datetime) -> int:
    """How many were confirmed until the end of that second."""
    return sum(each.replace(microsecond=0) <= moment for each in pod.redis.confirmed)


def assert_everything_delivered_can_be_restored(pod: Pod) -> None:
    for each in pod.archiver.delivered:
        moment = each.first
        while moment <= each.last:
            assert pod.store.restored(moment) == writes_until(pod, moment), f"{moment} of {each}"
            moment += SECOND
