import re
from datetime import datetime, timedelta

import pytest
from unit.core.examples import NOON, archive, identity

from dbaas.core.archive import Archive, Check, Range, Result
from dbaas.core.check import (
    Contents,
    FailedError,
    PostponedError,
    Restored,
    judge,
    look_at,
    next_one,
    scratch_metadata,
    trouble,
)
from dbaas.core.model import Manifest

MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)
OLD, NEW = "20261130T030000", "20261201T030000"


def checked(at: datetime, backup: str = NEW, result: Result = Result.EQUAL) -> Archive:
    """One with the newest backup NEW, and a check at that time."""
    return archive(name=f"checked-{at}", uid=f"uid-{at}", comparable=NEW, check=Check(at, backup, result, "no disk"))


AT_ONCE, ONE_MINUTE_LESS, AFTER_AN_HOUR = 0 * HOUR, HOUR - MINUTE, HOUR


@pytest.mark.parametrize(
    ("one", "due"),
    [
        # There is nothing that it could be compared with.
        (archive(), []),
        (archive(comparable=NEW), [AT_ONCE, ONE_MINUTE_LESS, AFTER_AN_HOUR]),
        (checked(NOON), []),
        # A backup came soon after the last one, or the last one was no good.
        (checked(NOON, OLD), [AFTER_AN_HOUR]),
        (checked(NOON, NEW, Result.DIFFERENT), [AFTER_AN_HOUR]),
        (checked(NOON, NEW, Result.FAILED), [AFTER_AN_HOUR]),
    ],
)
def test_a_new_backup_is_checked_once_and_a_bad_one_every_hour(one: Archive, due: list[timedelta]) -> None:
    times = (AT_ONCE, ONE_MINUTE_LESS, AFTER_AN_HOUR)
    assert [after for after in times if next_one([one], {}, NOON + after)] == due


def test_whoever_has_waited_for_the_longest_time_comes_first() -> None:
    never = archive(name="never", uid="uid-never", comparable=NEW)
    older, newer = checked(NOON - 2 * DAY, OLD), checked(NOON - DAY, OLD)
    assert next_one([newer, never, older], {}, NOON) == never
    # There was no room for it a minute ago.
    tried = {"uid-never": NOON - MINUTE}
    assert next_one([newer, never, older], tried, NOON) == older
    assert next_one([never], tried, NOON) is None
    assert next_one([never], tried, NOON - MINUTE + HOUR) == never
    assert next_one([], {}, NOON) is None


def test_what_is_made_for_a_check_belongs_to_the_archive_and_has_a_name_that_no_database_can_have() -> None:
    metadata = scratch_metadata(archive(uid="0a1b2c3d-1111-2222-3333-444455556666"))
    assert identity({"apiVersion": "v1", "kind": "Pod", "metadata": metadata}) == (
        "v1 Pod shop/check-0a1b2c3d-1111-2222-3333-444455556666"
    )
    # CloudNativePG takes 50 characters, and customers have 40.
    assert 40 < len(metadata["name"]) <= 50
    assert metadata["labels"] == {"dbaas.internal/check": "orders-0a1b2c3d"}
    assert metadata["ownerReferences"] == [
        {
            "apiVersion": "dbaas.internal/v1alpha1",
            "kind": "Archive",
            "name": "orders-0a1b2c3d",
            "uid": "0a1b2c3d-1111-2222-3333-444455556666",
        }
    ]


def pod(phase: str = "Running", **status: object) -> Manifest:
    metadata = {"name": "check-1", "uid": "uid-1", "resourceVersion": "1", "labels": {}}
    return {"metadata": metadata, "status": {"phase": phase, **status}}


def container(name: str, code: int, **ended: str) -> Manifest:
    return {"name": name, "state": {"terminated": {"exitCode": code, "reason": "Error", **ended}}}


def test_nobody_gives_up_a_restore_that_goes_on() -> None:
    placed = {"type": "PodScheduled", "status": "True", "message": "", "lastTransitionTime": "2026-12-01T12:00:00Z"}
    healthy = [pod(), pod("Pending"), pod("Succeeded", containerStatuses=[container("compare", 0)])]
    look_at([*healthy, pod(conditions=[placed])], NOON, NOON + 30 * MINUTE - timedelta(seconds=1))
    look_at([], NOON, NOON)


def test_a_restore_that_takes_too_long_has_failed() -> None:
    with pytest.raises(FailedError, match=r"^it is not restored after 30 minutes$"):
        look_at([pod()], NOON, NOON + 30 * MINUTE)


def test_a_check_without_a_place_says_nothing_about_the_backup() -> None:
    full = {
        "type": "PodScheduled",
        "status": "False",
        "reason": "Unschedulable",
        "message": "0/3 nodes are available: 3 Insufficient memory. preemption: not eligible",
        "lastTransitionTime": "2026-12-01T12:00:00Z",
    }
    look_at([pod("Pending", conditions=[full])], NOON, NOON + timedelta(seconds=59))
    with pytest.raises(PostponedError, match=r"^0/3 nodes are available: 3 Insufficient memory$"):
        look_at([pod("Pending", conditions=[full])], NOON, NOON + MINUTE)


def test_neither_does_one_that_had_to_make_room() -> None:
    message = "default-scheduler: preempting to accommodate a higher priority pod"
    moved = {"type": "DisruptionTarget", "status": "True", "message": message}
    with pytest.raises(PostponedError, match=re.escape(message)):
        look_at([pod("Failed", conditions=[moved])], NOON, NOON)
    look_at([pod(conditions=[moved | {"status": "False"}])], NOON, NOON)


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (
            {
                "initContainerStatuses": [
                    container("fetch", 1, message="Traceback\n  File\nError: no log up to there\n")
                ]
            },
            "fetch: Error: no log up to there",
        ),
        (
            {
                "initContainerStatuses": [container("fetch", 0, message="all is well")],
                "containerStatuses": [container("compare", 1, message="RDB CRC error")],
            },
            "compare: RDB CRC error",
        ),
        ({"containerStatuses": [container("compare", 137, reason="OOMKilled")]}, "compare: OOMKilled"),
        ({"containerStatuses": [{"name": "compare", "state": {}}], "reason": "Evicted"}, "Evicted"),
        ({}, "for no reason that is known"),
    ],
)
def test_why_a_restore_has_failed(status: Manifest, message: str) -> None:
    with pytest.raises(FailedError) as caught:
        look_at([pod(), pod("Failed", **status)], NOON, NOON)
    assert str(caught.value) == message


ORDERS = {"public.orders": (7, "123"), "public.customers": (2, "99")}


@pytest.mark.parametrize(
    ("with_the_log", "result", "message"),
    [
        (ORDERS, Result.EQUAL, ""),
        (
            ORDERS | {"public.orders": (8, "124")},
            Result.DIFFERENT,
            "public.orders: 7 by itself, 8 with the log",
        ),
        (
            ORDERS | {"public.orders": (7, "124")},
            Result.DIFFERENT,
            "public.orders: 7 by itself, 7 with the log, and not the same ones",
        ),
        (ORDERS | {"public.new": (0, "")}, Result.DIFFERENT, "public.new is only there with the log"),
        ({"public.orders": (7, "123")}, Result.DIFFERENT, "public.customers is only there without the log"),
    ],
)
def test_two_ways_to_the_same_moment_are_compared(with_the_log: Contents, result: Result, message: str) -> None:
    found = judge(archive(comparable=NEW), Restored(ORDERS, 50), Restored(with_the_log, 70), NOON)
    assert found == Check(NOON, NEW, result, message, 70)
    assert judge(archive(comparable=NEW), Restored(ORDERS, 80), Restored(with_the_log, 70), NOON).seconds == 80


def test_the_customer_hears_of_a_bad_backup() -> None:
    assert trouble(checked(NOON), NOON + 2 * DAY, grows=True) == ""
    for grows in (True, False):
        failed, different = (checked(NOON, NEW, result) for result in (Result.FAILED, Result.DIFFERENT))
        assert trouble(failed, NOON, grows=grows) == "the last check of a backup has failed: no disk"
        assert trouble(different, NOON, grows=grows) == (
            "a backup is not the same as the one before it with the log: no disk"
        )


def test_the_customer_hears_when_nobody_checks_any_more() -> None:
    message = "no backup was checked for two days"
    assert trouble(checked(NOON), NOON + 2 * DAY + MINUTE, grows=True) == message
    unchecked = archive(comparable=NEW, ranges=(Range(NOON + DAY, NOON + DAY), Range(NOON, NOON + HOUR)))
    assert trouble(unchecked, NOON + 2 * DAY, grows=True) == ""
    assert trouble(unchecked, NOON + 2 * DAY + MINUTE, grows=True) == message
    # There is nothing to be compared yet, or nothing at all, or nothing any more.
    assert trouble(archive(ranges=(Range(NOON, NOON),)), NOON + 9 * DAY, grows=True) == ""
    assert trouble(archive(), NOON, grows=True) == ""
    assert trouble(archive(comparable=NEW), NOON, grows=True) == ""


def test_of_a_deleted_database_no_backup_comes_that_somebody_could_check() -> None:
    late = NOON + 2 * DAY + MINUTE
    assert trouble(checked(NOON), late, grows=False) == ""
    assert trouble(checked(NOON, OLD), late, grows=False) == "no backup was checked for two days"
