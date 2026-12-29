"""Which moments of a Redis database can be restored: what its archivers say that they have delivered.

`src/dbaas_archiver` runs beside each server. What it sends are sessions: a base, which is a copy of all data, and the
log since then.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from dbaas.core.archive import KEPT, Archive, Range, lateness

_SECOND = timedelta(seconds=1)


@dataclass(frozen=True)
class Report:
    """What one archiver has delivered since it was started."""

    # Each session is a range with one base.
    sessions: tuple[Range, ...]
    # What is wrong there just now, or nothing.
    message: str
    # The last session whose base can be compared with the one before it, or nothing.
    comparable: str = ""


def parse_report(report: Mapping[str, Any]) -> Report:
    sessions = []
    for each in report["sessions"]:
        first, last = datetime.fromisoformat(each["from"]), datetime.fromisoformat(each["until"])
        sessions.append(Range(first, last, bases=(first,)))
    return Report(tuple(sessions), report["message"], report["comparable"])


def extended(archive: Archive, reports: Sequence[Report]) -> Archive:
    """What can be restored, now that all of this is at the second site."""
    known = [*archive.ranges, *(session for report in reports for session in report.sessions)]
    ranges: list[Range] = []
    for each in sorted(known, key=lambda one: one.first):
        if ranges and each.first <= ranges[-1].last + _SECOND:
            ranges.append(_joined(ranges.pop(), each))
        else:
            ranges.append(each)
    # The names begin with the time.
    comparable = max([archive.comparable, *(report.comparable for report in reports)])
    return replace(archive, ranges=tuple(reversed(ranges)), comparable=comparable)


def _joined(one: Range, other: Range) -> Range:
    return Range(one.first, max(one.last, other.last), bases=_first_of_each_hour([*one.bases, *other.bases]))


def _first_of_each_hour(bases: Iterable[datetime]) -> tuple[datetime, ...]:
    """A busy Redis makes a new one every few minutes, and nobody needs a list of a thousand of them."""
    found: dict[datetime, datetime] = {}
    for each in sorted(bases):
        found.setdefault(each.replace(minute=0, second=0), each)
    return tuple(found.values())


def kept(archive: Archive, now: datetime) -> Archive:
    """A range begins with the oldest base in it, and is gone when that was the last one."""
    ranges = []
    for each in archive.ranges:
        bases = tuple(base for base in each.bases if now - base <= KEPT)
        if bases:
            ranges.append(replace(each, first=bases[0], bases=bases))
    return replace(archive, ranges=tuple(ranges))


def trouble(archive: Archive, reports: Sequence[Report], now: datetime) -> str:
    late = lateness(archive, now)
    return "; ".join([late, *sorted({each.message for each in reports if each.message})]) if late else ""
