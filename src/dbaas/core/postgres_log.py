"""Which moments of a PostgreSQL database can be restored: from its base backups, its log, and our marks in the log.

A base backup and the log from there on lead to any moment. But PostgreSQL recognises a moment only by a commit that
comes after it. So the platform commits something of its own from time to time, and that is a mark.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from dbaas.core.archive import KEPT, KIND, Archive, Delivery, Range, lateness
from dbaas.core.model import API_VERSION, GROUP, Manifest
from dbaas.core.postgres import BACKUP_PLUGIN, CLUSTER_API_VERSION

ARCHIVE_LABEL = f"{GROUP}/archive"
_SECOND = timedelta(seconds=1)
# A new primary has other work at first, and its replicas are not back yet.
_AFTER_A_FAILOVER = timedelta(seconds=60)
_AFTER_A_FAILURE = timedelta(minutes=5)
_EVERY = timedelta(hours=24)
# The first one gets company soon. When there are two, the platform can find out whether the log is good, too.
_FIRST_IS_ALONE = timedelta(minutes=10)
# Whoever restores a database reads its log since the last base backup. A file of the log is closed after a minute at
# the latest, so this is a quiet day. A busy database gets its next base backup sooner.
_FILES = 24 * 60
# How late PostgreSQL may be when it closes a file of its log.
_LATE = timedelta(seconds=15)
# No base backup takes that long. Whoever was at it is gone.
_LONGEST = timedelta(hours=1)
# PostgreSQL makes one every five minutes, unless nobody has written since the last one.
_CHECKPOINT_IS_OLD = timedelta(minutes=10)


@dataclass(frozen=True)
class Mark:
    """A commit of ours. Everything that was confirmed to a customer before `at` stands in front of it in the log."""

    at: datetime
    lsn: str
    # The file of the log that it is in. The name begins with the timeline.
    file: str
    # What PostgreSQL says about its transactions as long as nobody has written since. Empty if somebody was writing
    # just then.
    silence: str


@dataclass(frozen=True)
class LogState:
    """What a primary says about its log."""

    at: datetime
    # Its transactions at that moment or a little later.
    transactions: str
    # The last file that has got to the second site, and the one that is being written.
    archived: str
    present: str
    # How many files have not got there yet.
    waiting: int
    # After how many seconds it closes a file that is not full. With 0 it leaves it open.
    closes_after: int
    # Up to where a replica has it, too. Empty if none is there just now. If the database shall have none, it is how far
    # the primary itself has got.
    replicated: str
    # When its last checkpoint was.
    checkpoint: datetime

    @property
    def is_thrown_away(self) -> bool:
        """The operator changes both together, and this is the one that PostgreSQL can be asked about."""
        return self.closes_after == 0


@dataclass(frozen=True)
class BaseBackup:
    """All files of a database, and the log of the time while they were read."""

    name: str
    ordered: datetime
    # The first second that can be restored with it, as soon as it is complete.
    first: datetime | None = None
    # The first file of the log that belongs to it, and the place in the log where it is complete.
    file: str = ""
    end: str = ""
    # What it is called at the second site.
    id: str = ""
    # Why it failed, if it did.
    error: str | None = None


def silence(before: str, number: int) -> str:
    """PostgreSQL's words for: transaction `number` was the last one, and none is going on.

    `before` is what it said just before that transaction.
    """
    return f"{number + 1}:{number + 1}:" if before == f"{number}:{number}:" else ""


def last_archived(marks: Sequence[Mark], log: LogState) -> Mark | None:
    """Our newest mark at the second site. What the present primary has sent says nothing about the one before it.

    A primary without replicas confirms nothing, but it goes on sending its log. If it is lost then, the next one has
    never heard of these marks.
    """
    there = [
        mark
        for mark in marks
        if timeline_of(mark.file) == timeline_of(log.archived)
        and mark.file <= log.archived
        and _place(mark.lsn) <= _place(log.replicated)
    ]
    return max(there, key=lambda mark: mark.at, default=None)


def is_mark_due(marks: Sequence[Mark], base_backups: Sequence[BaseBackup], log: LogState) -> bool:
    """After every change, and after every base backup: nobody can stop at a mark that lies before the end of it."""
    if not marks or log.transactions != marks[-1].silence:
        return True
    return any(each.first > marks[-1].at for each in base_backups if each.first)


def is_file_overdue(marks: Sequence[Mark], log: LogState) -> bool:
    """For five minutes after it has started, PostgreSQL forgets to close the files of its log.

    Its checkpointer does that. It sets its alarm while the recovery is not over, when no file has to be closed yet.
    """
    allowed = timedelta(seconds=log.closes_after) + _LATE
    return any(mark.file == log.present and log.at - mark.at > allowed for mark in marks)


def is_checkpoint_old(log: LogState) -> bool:
    """A replica begins a base backup with the file that the last checkpoint is in, and that file has to outlive it.

    The second site drops both after nine days. If a database was quiet, or switched off, its file is days older.
    """
    return log.at - log.checkpoint > _CHECKPOINT_IS_OLD


def goes_on(archive: Archive, timeline: int) -> bool:
    """Whether the log of this timeline makes the newest range longer: from its last mark on, nothing is missing."""
    if not archive.ranges or archive.ranges[0].timeline != timeline:
        return False
    return not archive.whole_from or file_at(archive.ranges[0].lsn, timeline) >= archive.whole_from


def _useful(archive: Archive, base_backups: Sequence[BaseBackup], timeline: int) -> list[BaseBackup]:
    """Those from which the present log leads on."""
    complete = [each for each in base_backups if each.first and timeline_of(each.file) == timeline]
    return [each for each in complete if each.file >= archive.whole_from]


def extended(archive: Archive, base_backups: Sequence[BaseBackup], mark: Mark, log: LogState) -> Archive:
    """What can be restored, now that this mark is at the second site."""
    timeline, before_the_mark = timeline_of(mark.file), _second_before(mark.at)
    if archive.ranges and _is_older(mark, archive.ranges[0]):
        # The last file that a primary has sent may be a note about a base backup, or one from before its own time.
        return archive
    last = _second_before(log.at) if log.transactions == mark.silence else before_the_mark
    beginnings = [each.first for each in _useful(archive, base_backups, timeline) if each.first]
    if goes_on(archive, timeline):
        present = archive.ranges[0]
        # Somebody may have put back a base backup that was taken out.
        first = min([present.first, *beginnings])
        longer = replace(present, first=first, last=max(last, present.last), marked=mark.at, lsn=mark.lsn)
        return replace(archive, ranges=(longer, *archive.ranges[1:]))
    # The last primary may have taken a part of its log with it. So a new range begins, with the first base backup that
    # was made since.
    if not beginnings or min(beginnings) > before_the_mark:
        return archive
    return replace(archive, ranges=(Range(min(beginnings), last, timeline, mark.at, mark.lsn), *archive.ranges))


def _is_older(mark: Mark, newest: Range) -> bool:
    if timeline_of(mark.file) != newest.timeline:
        return timeline_of(mark.file) < newest.timeline
    return newest.marked is not None and mark.at < newest.marked


def kept(archive: Archive, base_backups: Sequence[BaseBackup]) -> Archive:
    """A range begins with the oldest base backup in it, and is gone when that was the last one."""
    ranges = []
    for each in archive.ranges:
        inside = [backup.first for backup in base_backups if backup.first and each.first <= backup.first <= each.last]
        if inside:
            ranges.append(replace(each, first=min(inside)))
    return replace(archive, ranges=tuple(ranges))


def next_base_backup(
    archive: Archive, base_backups: Sequence[BaseBackup], file: str, primary_since: datetime, now: datetime
) -> Manifest | None:
    """The order for it, if it is time for one. The log has got to `file`."""
    latest = _latest(base_backups)
    if latest and not latest.first and now - latest.ordered < (_LONGEST if latest.error is None else _AFTER_A_FAILURE):
        return None
    useful = _useful(archive, base_backups, timeline_of(file))
    if not useful:
        # The primary begins with a checkpoint of now. A replica begins with the last one that it knows, and that may be
        # the former primary's.
        return new_base_backup(archive, now, "primary") if now - primary_since >= _AFTER_A_FAILOVER else None
    last = max(useful, key=lambda each: each.ordered)
    is_time = now - last.ordered >= (_FIRST_IS_ALONE if len(useful) == 1 else _EVERY)
    is_much = number_of(file) - number_of(last.file) >= _FILES
    return new_base_backup(archive, now, "prefer-standby") if is_time or is_much else None


def comparable(archive: Archive, base_backups: Sequence[BaseBackup]) -> tuple[BaseBackup, BaseBackup] | None:
    """The newest two in the same range. All of the log up to the end of the second one has arrived."""
    for span in archive.ranges:
        arrived = [each for each in base_backups if span.marked and is_in(span, each, span.marked)]
        if len(arrived) > 1:
            former, latest = sorted(arrived, key=lambda each: each.ordered)[-2:]
            return former, latest
    return None


def is_in(span: Range, backup: BaseBackup, end: datetime) -> bool:
    """Whether this one, once it is complete, leads to a part of the range before `end`."""
    first = backup.first
    return first is not None and timeline_of(backup.file) == span.timeline and span.first <= first <= end


def useless(base_backups: Sequence[BaseBackup], now: datetime) -> list[BaseBackup]:
    """Those that are too old, and those that never became one. What a failure has to say is kept until the next try."""
    latest = _latest(base_backups)
    return [each for each in base_backups if now - each.ordered > KEPT or (not each.first and each != latest)]


def trouble(archive: Archive, base_backups: Sequence[BaseBackup], now: datetime) -> str:
    if archive.delivery in {Delivery.GIVEN_UP, Delivery.RESUMES}:
        return "the second site does not take the log, and what is written now cannot be restored"
    latest = _latest(base_backups)
    if latest and latest.error is not None:
        return f"the last base backup failed: {latest.error}"
    return lateness(archive, now)


def new_base_backup(archive: Archive, now: datetime, server: str) -> Manifest:
    """An order for CloudNativePG. It belongs to the archive, and not to the database."""
    return {
        "apiVersion": CLUSTER_API_VERSION,
        "kind": "Backup",
        "metadata": {
            "namespace": archive.customer,
            "name": f"{archive.name}-{now:%y%m%d%H%M%S}",
            "labels": {ARCHIVE_LABEL: archive.name},
            "ownerReferences": [{"apiVersion": API_VERSION, "kind": KIND, "name": archive.name, "uid": archive.uid}],
        },
        "spec": {
            "cluster": {"name": archive.database},
            "target": server,
            "method": "plugin",
            "pluginConfiguration": {"name": BACKUP_PLUGIN},
        },
    }


def parse_base_backup(manifest: Mapping[str, Any]) -> BaseBackup:
    metadata, status = manifest["metadata"], manifest.get("status", {})
    backup = BaseBackup(name=metadata["name"], ordered=datetime.fromisoformat(metadata["creationTimestamp"]))
    if status.get("phase") == "failed":
        return replace(backup, error=status.get("error", "for no reason that is known"))
    if status.get("phase") != "completed":
        return backup
    # The time is cut off to a second.
    first = datetime.fromisoformat(status["stoppedAt"]) + _SECOND
    return replace(backup, first=first, file=status["beginWal"], end=status["endLSN"], id=status["backupId"])


def _second_before(moment: datetime) -> datetime:
    """The last one that was over by then."""
    return moment.replace(microsecond=0) - _SECOND


def _latest(base_backups: Sequence[BaseBackup]) -> BaseBackup | None:
    return max(base_backups, key=lambda each: each.ordered, default=None)


def timeline_of(file: str) -> int:
    return int(file[:8] or "0", 16)


def _place(lsn: str) -> tuple[int, int]:
    """PostgreSQL writes a place in the log as two hexadecimal numbers."""
    high, _, low = lsn.partition("/")
    return int(high or "0", 16), int(low or "0", 16)


def file_at(lsn: str, timeline: int) -> str:
    """A file has 16 MiB."""
    high, low = _place(lsn)
    return f"{timeline:08X}{high:08X}{low >> 24:08X}"


def number_of(file: str) -> int:
    """After the timeline come two more numbers of eight digits, and the second one begins anew after 255."""
    high, low = divmod(int(file[8:], 16), 2**32)
    return high * 256 + low
