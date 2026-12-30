from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from unit.core.examples import NOON, archive

from dbaas.core.archive import Archive, Delivery, Range
from dbaas.core.delivery import decide
from dbaas.core.model import PLANS
from dbaas.core.postgres_log import LogState

SECOND, MINUTE = timedelta(seconds=1), timedelta(minutes=1)
LONG_AGO = NOON - 10 * MINUTE

# Its last mark is in file 7 of the third primary, and that one is still the primary.
FINE = archive(ranges=(Range(NOON - 60 * MINUTE, LONG_AGO, 3, LONG_AGO, "0/7000060"),))
GIVEN_UP = replace(FINE, delivery=Delivery.GIVEN_UP, since=LONG_AGO)
RESUMES = replace(FINE, delivery=Delivery.RESUMES, since=LONG_AGO)


def log(number: int = 9, *, timeline: int = 3, waiting: int = 0, closes_after: int = 60) -> LogState:
    def name(number: int) -> str:
        return f"{timeline:08X}{number:016X}"

    return LogState(NOON, "", name(number - 1), name(number), waiting, closes_after, replicated="", checkpoint=NOON)


def decided(before: Archive, log: LogState, fails_since: datetime | None = None, *, is_there: bool = True) -> Archive:
    return decide(before, log, fails_since, is_there=is_there)


def test_a_delivery_that_works_leaves_nothing_in_the_archive() -> None:
    assert decided(FINE, log()) == FINE
    # A change of primary takes some seconds, and so does a file.
    assert decided(FINE, log(waiting=2), NOON - 29 * SECOND) == FINE


def test_the_log_waits_while_the_second_site_is_away() -> None:
    waits = decided(FINE, log(waiting=1), NOON - 30 * SECOND, is_there=False)
    assert waits == replace(FINE, delivery=Delivery.WAITS, since=NOON)
    later = replace(log(waiting=2), at=NOON + 60 * MINUTE)
    assert decided(waits, later, LONG_AGO, is_there=False) == waits
    # Nothing was lost.
    assert decided(waits, later) == FINE


@pytest.mark.parametrize(("plan", "files"), [("small", 64), ("medium", 256)])
def test_the_log_is_given_up_before_the_disk_is_full(plan: str, files: int) -> None:
    fine = replace(FINE, plan=PLANS[plan])
    kept, rush = files // 4, files // 2
    assert decided(fine, log(waiting=kept), LONG_AGO).delivery is Delivery.WAITS
    assert decided(fine, log(waiting=kept + 1), LONG_AGO) == replace(fine, delivery=Delivery.GIVEN_UP, since=NOON)
    # Somebody writes faster than the second site takes it, and that may be over soon.
    assert decided(fine, log(waiting=rush)).delivery is Delivery.WORKS
    assert decided(fine, log(waiting=rush + 1)) == replace(fine, delivery=Delivery.GIVEN_UP, since=NOON)


@pytest.mark.parametrize(
    "before",
    [
        archive(),
        # Of another primary, so nothing that comes now makes it longer. The former one has to wait for nothing.
        replace(FINE, ranges=(replace(FINE.ranges[0], timeline=2),)),
        # The log was given up since, and there is no base backup yet.
        replace(FINE, whole_from=f"{3:08X}{8:016X}"),
    ],
)
def test_log_that_leads_nowhere_does_not_wait(before: Archive) -> None:
    assert decided(before, log(waiting=1), LONG_AGO).delivery is Delivery.GIVEN_UP
    assert decided(before, log(waiting=1), NOON - 29 * SECOND).delivery is Delivery.WORKS


def test_a_range_goes_on_whose_last_mark_came_after_the_log_was_whole_again() -> None:
    since = replace(FINE, whole_from=f"{3:08X}{7:016X}")
    assert decided(since, log(waiting=1), LONG_AGO).delivery is Delivery.WAITS


def test_what_was_given_up_is_tried_again_when_the_second_site_is_back() -> None:
    just_now = replace(GIVEN_UP, since=NOON - 2 * MINUTE + SECOND)
    thrown_away = log(closes_after=0)
    assert decided(GIVEN_UP, thrown_away, is_there=False) == GIVEN_UP
    # Whoever answers does not always take something, too.
    assert decided(just_now, thrown_away) == just_now
    due = replace(GIVEN_UP, since=NOON - 2 * MINUTE)
    assert decided(due, thrown_away) == replace(due, delivery=Delivery.RESUMES, since=NOON)


def test_the_log_is_whole_again_from_the_file_on_in_which_postgresql_has_heard_of_it() -> None:
    assert decided(RESUMES, log(closes_after=0)) == RESUMES
    assert decided(RESUMES, log(12)) == replace(FINE, whole_from=f"{3:08X}{12:016X}")


def test_log_that_was_thrown_away_without_a_decision_is_missing_all_the_same() -> None:
    for before in (FINE, replace(FINE, delivery=Delivery.WAITS, since=LONG_AGO)):
        assert decided(before, log(closes_after=0)) == replace(before, delivery=Delivery.RESUMES, since=NOON)
