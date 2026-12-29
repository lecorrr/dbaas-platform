"""What becomes of the log of a PostgreSQL that the second site does not take.

PostgreSQL keeps every file of its log until the second site has it. Without an end to that its disk would be full one
day, and nobody could write any more. And a former primary does not come back before all of its log is delivered.

So there is a point where the platform gives up the history, and not the database. The primary throws its log away until
the second site is back, and a new history begins with a base backup. The archive says so before anything is thrown
away. That way no range in it ever has a hole.
"""

from dataclasses import replace
from datetime import datetime, timedelta

from dbaas.core.archive import Archive, Delivery
from dbaas.core.postgres_log import LogState, goes_on, timeline_of

# A change of primary interrupts the delivery, too, for some seconds.
_FAILS_AFTER = timedelta(seconds=30)
# The second site may answer and still not take anything. Then this is how often it is tried again.
_NEXT_TRY_AFTER = timedelta(minutes=2)
_FILES_PER_GIB = 1024 // 16


def decide(archive: Archive, log: LogState, fails_since: datetime | None, *, is_there: bool) -> Archive:
    """What shall become of the log from now on. `is_there` says whether the second site answers."""
    if archive.delivery is Delivery.GIVEN_UP:
        is_time = archive.since is not None and log.at - archive.since >= _NEXT_TRY_AFTER
        return _turned(archive, Delivery.RESUMES, log.at) if is_there and is_time else archive
    if log.is_thrown_away:
        return _turned(archive, Delivery.RESUMES, log.at)
    if archive.delivery is Delivery.RESUMES:
        # PostgreSQL has heard of it, and this file is still open.
        archive = replace(archive, whole_from=log.present)
    fails = fails_since is not None and log.at - fails_since >= _FAILS_AFTER
    if _is_too_much(archive, log, fails=fails) or (fails and not goes_on(archive, timeline_of(log.present))):
        return _turned(archive, Delivery.GIVEN_UP, log.at)
    return _turned(archive, Delivery.WAITS if fails else Delivery.WORKS, log.at)


def _is_too_much(archive: Archive, log: LogState, *, fails: bool) -> bool:
    """A quarter of the disk is full of log anyway, for replicas that come back. More is only for a rush."""
    files_on_disk = archive.plan.disk_gib * _FILES_PER_GIB
    return log.waiting > (files_on_disk // 4 if fails else files_on_disk // 2)


def _turned(archive: Archive, delivery: Delivery, at: datetime) -> Archive:
    if delivery is archive.delivery:
        return archive
    return replace(archive, delivery=delivery, since=None if delivery is Delivery.WORKS else at)
