"""An archive: what the second site has of one database, and which moments can be restored from it.

It outlives its database. The day on which a database is deleted by mistake is the day on which its archive is needed.
"""

from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from dbaas.core.model import API_VERSION, PLANS, Database, Engine, Manifest, Plan

KIND = "Archive"
# How long a base backup is offered for a restore, so that any moment of the last seven days can come back. The second
# site keeps it for longer than that, and lets nobody delete it before.
KEPT = timedelta(days=8)
# When something should have arrived again by now.
_LATE = timedelta(minutes=5)


@dataclass(frozen=True)
class Range:
    """Every second of it can be restored, the first and the last one included."""

    first: datetime
    last: datetime
    # Of PostgreSQL. It counts its primaries, and each of them begins a new timeline.
    timeline: int = 0
    # Our last mark in the log. Nothing that comes after it in this range has changed anything.
    marked: datetime | None = None
    lsn: str = ""
    # Of Redis: from when on there is a base that a restore can begin with, the oldest one first.
    bases: tuple[datetime, ...] = ()


class Result(StrEnum):
    EQUAL = "equal"
    DIFFERENT = "different"
    FAILED = "failed"


@dataclass(frozen=True)
class Check:
    """A backup was restored twice: by itself, and from the one before it together with the log. `check` says why."""

    at: datetime
    backup: str
    result: Result
    # What is different, or why it failed.
    message: str = ""
    # How long the slower one of the two took.
    seconds: int = 0


class Delivery(StrEnum):
    """What becomes of the log of a PostgreSQL. `delivery` decides that, and the operator does it."""

    WORKS = "works"
    # The second site does not take it just now, and the primary keeps it.
    WAITS = "waits"
    # The primary throws it away.
    GIVEN_UP = "given up"
    # It shall be delivered again. PostgreSQL has not heard of that yet.
    RESUMES = "resumes"


@dataclass(frozen=True)
class Archive:
    customer: str
    name: str
    uid: str
    # What the database was.
    database: str
    engine: Engine
    version: str
    plan: Plan
    # The newest one comes first.
    ranges: tuple[Range, ...] = ()
    # The newest backup that has one before it to be compared with. All of the log between them has arrived.
    comparable: str = ""
    check: Check | None = None
    delivery: Delivery = Delivery.WORKS
    # Since when it is no longer as it should be.
    since: datetime | None = None
    # The first file of the log of which it is certain that all later ones get to the second site. Empty if the log was
    # never given up.
    whole_from: str = ""


class NotRestorableError(Exception):
    """The second site does not have what somebody wants back. The message says what it has."""


class NotYetError(NotRestorableError):
    """It may still arrive."""


def require_same_kind(archive: Archive, order: Database) -> None:
    """Raises NotRestorableError if the order asks for another kind of database."""
    if (archive.engine, archive.version) != (order.engine, order.version):
        raise NotRestorableError(f"{archive.name} is a {archive.engine} {archive.version}")
    if archive.plan.disk_gib > order.plan.disk_gib:
        raise NotRestorableError(f"{archive.name} needs the plan {archive.plan.name}")


def range_with(archive: Archive, moment: datetime | None) -> Range:
    """The range that this second lies in. Without a moment it is the newest one."""
    if not archive.ranges:
        raise NotYetError(f"nothing of {archive.name} can be restored yet")
    if moment is None:
        return archive.ranges[0]
    for each in archive.ranges:
        if each.first <= moment <= each.last:
            return each
    before = max((each.last for each in archive.ranges if each.last < moment), default=None)
    after = min((each.first for each in archive.ranges if moment < each.first), default=None)
    if after is None:
        raise NotYetError(f"the second site has {archive.name} until {_text(before)}")
    if before is None:
        raise NotRestorableError(f"{archive.name} goes back to {_text(after)} and no further")
    raise NotRestorableError(f"of {archive.name} nothing can be restored between {_text(before)} and {_text(after)}")


def choose(archives: Sequence[Archive], moment: datetime | None, growing: Set[str]) -> Archive:
    """The one of these that has this second, or else one that may still get it.

    Those that grow belong to databases that work.
    """
    if not archives:
        raise NotRestorableError("there is nothing of that name")
    if moment is None and len(archives) > 1:
        raise NotRestorableError(f"say which one: {', '.join(sorted(each.name for each in archives))}")
    hopes, refusals = [], []
    for each in archives:
        try:
            range_with(each, moment)
        except NotRestorableError as error:
            if isinstance(error, NotYetError) and each.name in growing:
                hopes.append(each)
            else:
                refusals.append(str(error))
        else:
            return each
    if hopes:
        return hopes[0]
    raise NotRestorableError("; ".join(refusals))


def new_archive(database: Database) -> Manifest:
    """It says what it is about, because the database may be gone when somebody wants to know."""
    spec = {
        "database": database.name,
        "engine": database.engine.value,
        "version": database.version,
        "plan": database.plan.name,
    }
    metadata = {"namespace": database.customer, "name": database.archive}
    return {"apiVersion": API_VERSION, "kind": KIND, "metadata": metadata, "spec": spec}


def parse_archive(manifest: Mapping[str, Any]) -> Archive:
    metadata, status = manifest["metadata"], manifest.get("status", {})
    return Archive(
        customer=metadata["namespace"],
        name=metadata["name"],
        uid=metadata["uid"],
        database=manifest["spec"]["database"],
        engine=Engine(manifest["spec"]["engine"]),
        version=manifest["spec"]["version"],
        plan=PLANS[manifest["spec"]["plan"]],
        ranges=tuple(
            Range(
                first=datetime.fromisoformat(each["from"]),
                last=datetime.fromisoformat(each["until"]),
                timeline=each.get("timeline", 0),
                marked=datetime.fromisoformat(each["marked"]) if "marked" in each else None,
                lsn=each.get("lsn", ""),
                bases=tuple(datetime.fromisoformat(base) for base in each.get("bases", [])),
            )
            for each in status.get("ranges", [])
        ),
        comparable=status.get("comparable", ""),
        check=_parse_check(status["check"]) if "check" in status else None,
        delivery=Delivery(status.get("delivery", Delivery.WORKS)),
        since=datetime.fromisoformat(status["since"]) if "since" in status else None,
        whole_from=status.get("wholeFrom", ""),
    )


def _parse_check(fields: Mapping[str, Any]) -> Check:
    return Check(
        at=datetime.fromisoformat(fields["at"]),
        backup=fields["backup"],
        result=Result(fields["result"]),
        message=fields.get("message", ""),
        seconds=fields.get("seconds", 0),
    )


def status_of(archive: Archive, message: str) -> Manifest:
    """What `parse_archive` reads again, and a word about what is wrong."""
    ranges = [
        _without_nothing(
            {
                "from": _text(each.first),
                "until": _text(each.last),
                "timeline": each.timeline,
                "marked": _text(each.marked),
                "lsn": each.lsn,
                "bases": [_text(base) for base in each.bases],
            }
        )
        for each in archive.ranges
    ]
    return _without_nothing(
        {
            "ranges": ranges,
            "comparable": archive.comparable,
            "check": fields_of(archive.check) if archive.check else None,
            "delivery": "" if archive.delivery is Delivery.WORKS else archive.delivery.value,
            "since": _text(archive.since),
            "wholeFrom": archive.whole_from,
            "message": message,
        }
    )


def fields_of(check: Check) -> Manifest:
    fields = {"at": _text(check.at), "backup": check.backup, "result": check.result.value, "message": check.message}
    return _without_nothing(fields | {"seconds": check.seconds})


def lateness(archive: Archive, now: datetime) -> str:
    """What to say about an archive that seems to be left behind, or nothing."""
    if not archive.ranges:
        return "nothing can be restored yet"
    return "nothing has arrived since then" if now - archive.ranges[0].last > _LATE else ""


def _without_nothing(fields: Mapping[str, Any]) -> Manifest:
    return {name: value for name, value in fields.items() if value}


def _text(moment: datetime | None) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if moment else ""
