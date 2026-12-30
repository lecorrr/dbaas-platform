"""Whether the backups are any good.

The newest one is restored by itself, and once more from the one before it together with the log. Both have to lead to
the same data, although no file of the one is used for the other. So with one backup after the other, all of them and
the whole log are read, and nobody has to stop writing for that.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from dbaas.core.archive import Archive, Check, Result
from dbaas.core.model import API_VERSION, GROUP, Manifest, parse_pod

CHECK_LABEL = f"{GROUP}/check"
# deploy/platform/backups.yaml has it. Everybody else goes first.
PRIORITY_CLASS = "dbaas-check"
# For the same archive. A busy database has a new backup every few minutes.
_PAUSE = timedelta(hours=1)
_LONGEST_RESTORE = timedelta(minutes=30)
_NO_ROOM_AFTER = timedelta(minutes=1)
_FORGOTTEN_AFTER = timedelta(days=2)
_NEVER = datetime.min.replace(tzinfo=UTC)

# Of each table, or of all keys: how many, and a checksum of all of them.
type Contents = Mapping[str, tuple[int, str]]


class FailedError(Exception):
    """The backup cannot be restored. The message says why."""


class PostponedError(Exception):
    """Something was in the way that says nothing about the backup."""


@dataclass(frozen=True)
class Restored:
    contents: Contents
    seconds: int


def scratch_metadata(archive: Archive) -> Manifest:
    """For what is thrown away again after the check, or together with the archive.

    No database can have a name of this length, so it has nothing in common with those of the customer.
    """
    owner = {"apiVersion": API_VERSION, "kind": "Archive", "name": archive.name, "uid": archive.uid}
    return {
        "namespace": archive.customer,
        "name": f"check-{archive.uid}",
        "labels": {CHECK_LABEL: archive.name},
        "ownerReferences": [owner],
    }


def next_one(archives: Sequence[Archive], tried: Mapping[str, datetime], now: datetime) -> Archive | None:
    """The one that has waited for the longest time. `tried` has the checks that came to nothing, by the uid."""

    def last_try(archive: Archive) -> datetime:
        return max(archive.check.at if archive.check else _NEVER, tried.get(archive.uid, _NEVER))

    due = [each for each in archives if _is_unchecked(each) and now - last_try(each) >= _PAUSE]
    return min(due, key=last_try, default=None)


def _is_unchecked(archive: Archive) -> bool:
    last = archive.check
    return archive.comparable != "" and (
        last is None or last.backup != archive.comparable or last.result is not Result.EQUAL
    )


def look_at(pods: Sequence[Manifest], began: datetime, now: datetime) -> None:
    """Raises an error if there is no use in waiting for what runs in them."""
    for each in pods:
        status, unscheduled = each["status"], parse_pod(each).unscheduled
        if unscheduled and now - unscheduled.since >= _NO_ROOM_AFTER:
            raise PostponedError(unscheduled.reason)
        for condition in status.get("conditions", []):
            if (condition["type"], condition["status"]) == ("DisruptionTarget", "True"):
                raise PostponedError(condition["message"])
        if status.get("phase") == "Failed":
            raise FailedError(_reason(each))
    if now - began >= _LONGEST_RESTORE:
        raise FailedError(f"it is not restored after {_LONGEST_RESTORE.total_seconds() / 60:.0f} minutes")


def _reason(pod: Manifest) -> str:
    """The last words of the program that has failed."""
    status = pod["status"]
    for each in (*status.get("initContainerStatuses", []), *status.get("containerStatuses", [])):
        ended = each["state"].get("terminated", {})
        if ended.get("exitCode"):
            words = ended.get("message", "").strip().rpartition("\n")[-1]
            return f"{each['name']}: {words or ended['reason']}"
    return str(status.get("reason", "for no reason that is known"))


def judge(archive: Archive, by_itself: Restored, with_the_log: Restored, now: datetime) -> Check:
    message = _differences(by_itself.contents, with_the_log.contents)
    result = Result.DIFFERENT if message else Result.EQUAL
    return Check(now, archive.comparable, result, message, max(by_itself.seconds, with_the_log.seconds))


def _differences(by_itself: Contents, with_the_log: Contents) -> str:
    """The first of them. If there is one, somebody has to look at everything anyway."""
    for name in sorted(by_itself.keys() | with_the_log.keys()):
        one, other = by_itself.get(name), with_the_log.get(name)
        if one is None or other is None:
            return f"{name} is only there {'with the log' if one is None else 'without the log'}"
        if one != other:
            numbers = f"{one[0]} by itself, {other[0]} with the log"
            return f"{name}: {numbers}" + (", and not the same ones" if one[0] == other[0] else "")
    return ""


def trouble(archive: Archive, now: datetime, *, grows: bool) -> str:
    """What to say about its last check, or nothing. If it grows, there is a new backup to check every day."""
    if archive.check and archive.check.result is Result.FAILED:
        return f"the last check of a backup has failed: {archive.check.message}"
    if archive.check and archive.check.result is Result.DIFFERENT:
        return f"a backup is not the same as the one before it with the log: {archive.check.message}"
    if not archive.comparable or not (grows or _is_unchecked(archive)):
        return ""
    last = archive.check.at if archive.check else min((each.first for each in archive.ranges), default=now)
    return "no backup was checked for two days" if now - last > _FORGOTTEN_AFTER else ""
