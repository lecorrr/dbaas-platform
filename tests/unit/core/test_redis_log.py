from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st
from unit.core.examples import NOON, archive

from dbaas.core.archive import KEPT, Range
from dbaas.core.model import Engine
from dbaas.core.redis_log import Report, extended, kept, parse_report, trouble

SECOND, MINUTE, HOUR = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
EMPTY = archive(name="carts-0a1b2c3d", database="carts", engine=Engine.REDIS, version="8")


def session(first: timedelta, last: timedelta) -> Range:
    return Range(NOON + first, NOON + last, bases=(NOON + first,))


def report(*sessions: Range, message: str = "") -> Report:
    return Report(sessions, message)


def test_a_session_is_a_range_that_begins_with_its_base() -> None:
    text = {
        "sessions": [{"name": "one", "from": "2026-12-01T12:00:00+00:00", "until": "2026-12-01T12:01:00+00:00"}],
        "comparable": "zero",
        "message": "nobody there",
    }
    assert parse_report(text) == Report((session(0 * MINUTE, 1 * MINUTE),), "nobody there", "zero")


def test_the_newest_base_that_can_be_compared_is_remembered() -> None:
    older, newer = "20261201T120000000000Z-carts-1", "20261201T130000000000Z-carts-0"
    archive = extended(EMPTY, [report(), Report((), "", newer), Report((), "", older)])
    assert archive.comparable == newer
    # The archivers forget it when they are started anew.
    assert extended(archive, [report(), Report((), "", older)]).comparable == newer
    assert extended(archive, []).comparable == newer
    assert extended(EMPTY, [report()]).comparable == ""


def test_sessions_without_a_second_between_them_are_one_range() -> None:
    first, second = session(0 * MINUTE, 5 * MINUTE), session(5 * MINUTE + SECOND, 9 * MINUTE)
    (one,) = extended(EMPTY, [report(first), report(second)]).ranges
    assert (one.first, one.last) == (NOON, NOON + 9 * MINUTE)


def test_a_second_that_nobody_vouches_for_begins_a_new_range_and_the_newest_comes_first() -> None:
    first, second = session(0 * MINUTE, 5 * MINUTE), session(5 * MINUTE + 2 * SECOND, 9 * MINUTE)
    assert extended(EMPTY, [report(first, second)]).ranges == (second, first)


def test_a_session_that_ends_before_the_range_does_makes_it_no_shorter() -> None:
    archive = replace(EMPTY, ranges=(session(0 * MINUTE, 9 * MINUTE),))
    assert extended(archive, [report(session(1 * MINUTE, 2 * MINUTE))]) == archive


def test_of_the_bases_the_first_one_of_each_hour_is_remembered() -> None:
    third = 20 * MINUTE + 7 * SECOND
    (one,) = extended(EMPTY, [report(*(session(number * third, (number + 1) * third) for number in range(7)))]).ranges
    assert one.bases == (NOON, NOON + 3 * third, NOON + 6 * third)


def test_a_range_loses_its_beginning_with_the_base_and_ends_with_the_last_one() -> None:
    archive = extended(EMPTY, [report(session(0 * HOUR, 24 * HOUR), session(24 * HOUR, 30 * HOUR))])
    assert kept(archive, NOON + KEPT) == archive
    (one,) = kept(archive, NOON + KEPT + SECOND).ranges
    assert one == session(24 * HOUR, 30 * HOUR)
    assert kept(archive, NOON + 24 * HOUR + KEPT + SECOND) == EMPTY


def test_an_archive_that_is_left_behind_says_what_is_wrong_with_the_archivers() -> None:
    reports = [report(message="nobody there"), report(message="nobody there"), report(message="")]
    assert trouble(EMPTY, reports, NOON) == "nothing can be restored yet; nobody there"
    assert trouble(EMPTY, [], NOON) == "nothing can be restored yet"
    up_to_date = replace(EMPTY, ranges=(session(0 * MINUTE, 5 * MINUTE),))
    assert trouble(up_to_date, reports, NOON + 5 * MINUTE) == ""


moments = st.tuples(st.integers(0, 3), st.integers(0, 9)).map(lambda two: two[0] * HOUR + two[1] * SECOND)
sessions = st.lists(st.tuples(moments, moments).map(lambda two: session(min(two), max(two))), max_size=6)


def covered(ranges: Iterable[Range], moments: Iterable[datetime]) -> list[bool]:
    return [any(each.first <= moment <= each.last for each in ranges) for moment in moments]


@given(sessions, sessions)
def test_the_ranges_are_the_seconds_of_all_sessions_whoever_says_so_and_when(
    one: list[Range], two: list[Range]
) -> None:
    archive = extended(EMPTY, [report(*one), report(*two)])
    # Nothing changes in between.
    ends = {end + step * SECOND for each in (*one, *two) for end in (each.first, each.last) for step in (-1, 0, 1)}
    assert covered(archive.ranges, ends) == covered((*one, *two), ends)
    assert extended(extended(EMPTY, [report(*two)]), [report(*one)]) == archive
    assert extended(archive, [report(*one)]) == archive
    begins = {each.first for each in (*one, *two)}
    assert all(set(each.bases) <= begins and each.bases[0] == each.first for each in archive.ranges)
