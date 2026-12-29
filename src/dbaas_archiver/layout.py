"""What lies where at the second site.

A session is a base and the log since then, in one folder. Its log arrives in pieces, whose names say where they belong
and how far they reach, so that nobody has to keep a list of them. No name is ever written twice.

    orders-1a2b3c4d/20261229T134231512309Z-orders-1/base-20261229T134229Z.rdb
    orders-1a2b3c4d/20261229T134231512309Z-orders-1/log-000000000000-000000004711-20261229T134234Z.gz
"""

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime

_SECOND = "%Y%m%dT%H%M%SZ"
_NAME = re.compile(
    r"[^/]+/(?P<session>[^/]+)/"
    r"(?:base-(?P<first>\d{8}T\d{6}Z)\.rdb|log-(?P<start>\d+)-(?P<end>\d+)-(?P<last>\d{8}T\d{6}Z|more)\.gz)"
)


@dataclass(frozen=True)
class Folder:
    """Where a session lies."""

    archive: str
    session: str

    def base(self, first: datetime) -> str:
        return f"{self.archive}/{self.session}/base-{_text(first)}.rdb"

    def piece(self, start: int, end: int, last: datetime | None) -> str:
        return f"{self.archive}/{self.session}/log-{start:012}-{end:012}-{_text(last) if last else 'more'}.gz"


@dataclass(frozen=True)
class Piece:
    """The log from byte `start` up to byte `end`, which is the first one of the next piece."""

    name: str
    start: int
    end: int
    # With this piece all is there that was confirmed until the end of that second. None if there was more to read.
    last: datetime | None


@dataclass(frozen=True)
class Session:
    name: str
    base: str
    # Every second from the first to the last one can be restored, these two included.
    first: datetime
    pieces: tuple[Piece, ...]

    @property
    def last(self) -> datetime | None:
        return max((piece.last for piece in self.pieces if piece.last), default=None)


def new_folder(archive: str, server: str, now: datetime) -> Folder:
    """The names of the sessions are in the order in which they began."""
    return Folder(archive, f"{now.astimezone(UTC):%Y%m%dT%H%M%S%fZ}-{server}")


def sessions(names: Iterable[str]) -> list[Session]:
    """All that can be restored, the newest one last. Without its base a session is worth nothing."""
    bases: dict[str, tuple[str, datetime]] = {}
    pieces: defaultdict[str, list[Piece]] = defaultdict(list)
    for name in names:
        found = _NAME.fullmatch(name)
        if found is None:
            continue
        if found["first"]:
            bases[found["session"]] = (name, _parse(found["first"]))
        else:
            last = None if found["last"] == "more" else _parse(found["last"])
            pieces[found["session"]].append(Piece(name, int(found["start"]), int(found["end"]), last))
    return [Session(name, *bases[name], _without_gaps(pieces[name])) for name in sorted(bases)]


def leading_to(there: Sequence[Session], moment: datetime | None) -> Session | None:
    """The base, and just as much of the log as is needed for this second. Without a moment it is all that there is."""
    if moment is None:
        # A new primary begins with an old base and a long log. Before all of that has arrived, the session of the one
        # before it knows more.
        reaching = [(each.last, each.name, each) for each in there if each.last]
        return max(reaching)[-1] if reaching else None
    for session in reversed(there):
        if session.first <= moment:
            for number, piece in enumerate(session.pieces, start=1):
                if piece.last and piece.last >= moment:
                    return replace(session, pieces=session.pieces[:number])
    return None


def up_to(session: Session, position: int) -> Session | None:
    """The base, and just as much of the log as is needed to get to this byte. None if that has not arrived."""
    for number, piece in enumerate(session.pieces, start=1):
        if piece.end >= position:
            return replace(session, pieces=session.pieces[:number])
    return session if position == 0 else None


def _without_gaps(pieces: Sequence[Piece]) -> tuple[Piece, ...]:
    """What comes after a gap is worth nothing."""
    ordered: list[Piece] = []
    for piece in sorted(pieces, key=lambda each: (each.start, each.end)):
        if piece.start != (ordered[-1].end if ordered else 0):
            break
        ordered.append(piece)
    return tuple(ordered)


def _text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(_SECOND)


def _parse(text: str) -> datetime:
    return datetime.strptime(text, _SECOND).replace(tzinfo=UTC)
