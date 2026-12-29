"""Sends all that a Redis writes to the second site, for as long as it is the primary.

What it sends are sessions: a base, and the log since then. After a start, of Redis or of this program, a session begins
with the base that is there and with all of its log. It ends when a newer base has arrived.
"""

import logging
from collections.abc import Callable
from concurrent.futures import Executor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from dbaas_archiver import aof, layout
from dbaas_archiver.server import State
from dbaas_archiver.session import Session, Store

log = logging.getLogger("dbaas.archiver")

# When the disk is busy, a customer is told that a write is safe before it is in the file, for 2 seconds at the most.
_NOT_IN_THE_FILE_YET = timedelta(seconds=3)
# It looks for new files more often. When Redis has much to write, one may come and go within seconds.
_BETWEEN_PIECES = timedelta(seconds=5)
# So a restore needs at most the log of one day.
_BASE_IS_OLD = timedelta(days=1)
# But the first one gets company soon. When there are two, the platform can find out whether the log is good, too.
_FIRST_IS_ALONE = timedelta(minutes=10)
_ASK_AGAIN = timedelta(minutes=10)
# So many sessions are remembered for whoever asks.
_REMEMBERED = 50


class Server(Protocol):
    def look(self) -> State | None: ...
    def rewrite_log(self) -> None: ...


@dataclass(frozen=True)
class Source:
    """Which Redis this is, and where its files are."""

    folder: Path
    archive: str
    server: str
    has_replicas: bool
    # What Redis has deleted stays on the disk until it was sent, but not more than this.
    most_held_bytes: int


@dataclass(frozen=True)
class Delivered:
    """Every second from the first to the last one can be restored, these two included."""

    session: str
    first: datetime
    last: datetime


def _needs_another(newest: Session, now: datetime) -> bool:
    return now - newest.first >= (_BASE_IS_OLD if newest.follows_another else _FIRST_IS_ALONE)


class Archiver:
    def __init__(
        self,
        source: Source,
        server: Server,
        store: Store,
        executor: Executor,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """The executor sends the bases, one after the other."""
        self._source = source
        self._server = server
        self._store = store
        self._executor = executor
        self._now = now
        # Of the primary that is followed here, or nothing.
        self._run = ""
        self._primary_since = self._sent = self._asked_for_base = now()
        # There are two of them while the base of the newer one is on its way.
        self._sessions: list[Session] = []
        self._delivered: dict[str, Delivered] = {}
        # The last session whose base can be compared with the one before it: that one and its log have arrived, too.
        self.comparable = ""
        self.is_done = True

    @property
    def delivered(self) -> list[Delivered]:
        """What has arrived since this program was started, the newest one last."""
        return list(self._delivered.values())

    @property
    def has_more(self) -> bool:
        return any(each.has_more for each in self._sessions)

    @property
    def held_bytes(self) -> int:
        return sum(each.held_bytes for each in self._sessions)

    def round(self) -> None:
        """Raises StoreError when the second site is away. The next round goes on from there."""
        now, state = self._now().replace(microsecond=0), self._server.look()
        if state and not state.is_primary:
            self.end("Redis is a replica")
            self._run = ""
        elif state and state.run != self._run:
            self.end("Redis has started anew")
            self._run, self._primary_since = state.run, now
        if self.held_bytes > self._source.most_held_bytes:
            self.end("too much of the disk is waiting to be sent")
        if state and state.is_primary and (self._sessions or state.has_files):
            self._follow(now)
        if self.has_more or state is None or now - self._sent >= _BETWEEN_PIECES:
            self._sent = now
            self._send(self._confirmed_until(state, now))
        self.is_done = not self._sessions or (state is None and not self.has_more)

    def end(self, reason: str) -> None:
        for each in self._sessions:
            log.info("%s ends: %s", each.name, reason)
            each.close()
        self._sessions = []

    def _follow(self, now: datetime) -> None:
        try:
            files = aof.find(self._source.folder)
            for each in self._sessions:
                each.follow(files)
            newest = self._sessions[-1] if self._sessions else None
            if newest and (len(self._sessions) == 2 or not newest.has_base):
                # Its base or the former log is still on its way. A third session would only add to that, and the log of
                # the newest one goes on through all bases.
                return
            if newest is None or newest.base != files.base:
                self._begin(files, newest)
            elif _needs_another(newest, now) and now - self._asked_for_base >= _ASK_AGAIN:
                self._asked_for_base = now
                self._server.rewrite_log()
        except aof.NoFilesError:
            return
        except aof.MissedError as error:
            self.end(str(error))

    def _begin(self, files: aof.Files, before: Session | None) -> None:
        # Whoever wants to know whether both are good can restore the first one up to there, and compare.
        notes = {"follows": before.name, "follows-bytes": str(before.position(files))} if before else {}
        folder = layout.new_folder(self._source.archive, self._source.server, self._now())
        self._sessions.append(Session(files, folder, self._primary_since, notes))
        log.info("%s begins with %s", folder.session, files.base)

    def _send(self, confirmed_until: datetime | None) -> None:
        for each in self._sessions:
            each.send_log(self._store, confirmed_until)
            each.send_base(self._store, self._executor)
            if each.has_base and each.last:
                self._delivered[each.name] = Delivered(each.name, each.first, each.last)
        for name in list(self._delivered)[:-_REMEMBERED]:
            del self._delivered[name]
        if len(self._sessions) == 2:
            former, newest = self._sessions
            if newest.name in self._delivered and former.last and former.last >= newest.first:
                log.info("%s ends: the next one has arrived", former.name)
                former.close()
                self._sessions, self.comparable = [newest], newest.name

    def _confirmed_until(self, state: State | None, now: datetime) -> datetime | None:
        """Until the end of this second everything that was confirmed is in the files.

        Whoever is the primary and cut off from the others has no replica. They may have a new primary by then, and
        confirm writes that are not in these files.
        """
        if state is None or not (state.is_primary and state.can_write):
            return None
        if not self._source.has_replicas:
            return now - _NOT_IN_THE_FILE_YET
        if state.lag_seconds is None:
            return None
        return now - max(_NOT_IN_THE_FILE_YET, timedelta(seconds=state.lag_seconds + 1))
