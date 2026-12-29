from datetime import timedelta

import pytest
from unit.archiver.fakes import ARCHIVE, NOON, SERVER

from dbaas_archiver.layout import Folder, Piece, Session, leading_to, new_folder, sessions, up_to

SECONDS = timedelta(seconds=1)
FOLDER = new_folder(ARCHIVE, SERVER, NOON + timedelta(milliseconds=250))


def names(folder: Folder = FOLDER) -> list[str]:
    """A base, and a log of three pieces: to 12:00:05, to where there was more to read, and to 12:00:15."""
    return [
        folder.base(NOON),
        folder.piece(0, 100, NOON + 5 * SECONDS),
        folder.piece(100, 300, None),
        folder.piece(300, 350, NOON + 15 * SECONDS),
    ]


def later(seconds: int) -> Folder:
    return new_folder(ARCHIVE, "carts-2", NOON + seconds * SECONDS)


def test_the_names_say_what_is_in_them() -> None:
    session = "carts-0a1b2c3d/20261201T120000250000Z-carts-1"
    assert names() == [
        f"{session}/base-20261201T120000Z.rdb",
        f"{session}/log-000000000000-000000000100-20261201T120005Z.gz",
        f"{session}/log-000000000100-000000000300-more.gz",
        f"{session}/log-000000000300-000000000350-20261201T120015Z.gz",
    ]


def test_a_session_is_read_from_its_names_in_any_order() -> None:
    base, first, second, third = names()
    pieces = (
        Piece(first, 0, 100, NOON + 5 * SECONDS),
        Piece(second, 100, 300, None),
        Piece(third, 300, 350, NOON + 15 * SECONDS),
    )
    (session,) = sessions([third, "carts-0a1b2c3d/something-else", first, base, second])
    assert session == Session(FOLDER.session, base, NOON, pieces)
    assert session.last == NOON + 15 * SECONDS


def test_without_its_base_a_log_is_worth_nothing() -> None:
    assert sessions(names()[1:]) == []


def test_what_comes_after_a_gap_is_worth_nothing() -> None:
    base, first, _, third = names()
    (session,) = sessions([base, first, third])
    assert [piece.name for piece in session.pieces] == [first]
    assert session.last == NOON + 5 * SECONDS


def test_an_empty_piece_only_says_how_far_the_log_reaches() -> None:
    empty = FOLDER.piece(350, 350, NOON + 45 * SECONDS)
    (session,) = sessions([*names(), empty])
    assert session.pieces[-1].name == empty
    assert session.last == NOON + 45 * SECONDS


def test_sessions_are_in_the_order_in_which_they_began() -> None:
    there = sessions([*names(later(90)), *names(later(30)), *names()])
    assert [session.name for session in there] == [FOLDER.session, later(30).session, later(90).session]


@pytest.mark.parametrize(("second", "pieces"), [(0, 1), (4, 1), (5, 1), (6, 3), (15, 3)])
def test_a_moment_needs_only_the_log_before_it(second: int, pieces: int) -> None:
    session = leading_to(sessions(names()), NOON + second * SECONDS)
    assert session
    assert [piece.name for piece in session.pieces] == names()[1 : pieces + 1]


@pytest.mark.parametrize("second", [-1, 16])
def test_a_moment_that_nobody_knows_cannot_be_restored(second: int) -> None:
    assert leading_to(sessions(names()), NOON + second * SECONDS) is None


def test_of_two_sessions_the_newer_one_leads_to_a_moment() -> None:
    newer = Folder(ARCHIVE, later(8).session)
    there = sessions([*names(), newer.base(NOON + 8 * SECONDS), newer.piece(0, 10, NOON + 12 * SECONDS)])
    found = [leading_to(there, NOON + second * SECONDS) for second in (7, 8, 12, 13)]
    assert [session.name if session else None for session in found] == [
        FOLDER.session,
        newer.session,
        newer.session,
        FOLDER.session,
    ]


def test_all_that_there_is_includes_what_nobody_has_vouched_for() -> None:
    last = FOLDER.piece(350, 400, None)
    session = leading_to(sessions([*names(), last]), None)
    assert session
    assert session.pieces[-1].name == last


def test_a_new_primary_whose_log_is_still_on_its_way_knows_less_than_the_one_before() -> None:
    new, promoted = later(30), NOON + 30 * SECONDS
    arrived = [*names(), new.base(promoted), new.piece(0, 5000, None)]
    before = leading_to(sessions(arrived), None)
    after = leading_to(sessions([*arrived, new.piece(5000, 5100, promoted)]), None)
    assert (before and before.name, after and after.name) == (FOLDER.session, new.session)


@pytest.mark.parametrize(("position", "pieces"), [(0, 1), (100, 1), (101, 2), (350, 3)])
def test_a_place_in_the_log_needs_only_the_log_before_it(position: int, pieces: int) -> None:
    session = up_to(sessions(names())[0], position)
    assert session
    assert [piece.name for piece in session.pieces] == names()[1 : pieces + 1]


def test_a_place_in_the_log_that_has_not_arrived_is_not_there() -> None:
    assert up_to(sessions(names())[0], 351) is None
    (only_a_base,) = sessions(names()[:1])
    assert up_to(only_a_base, 0) == only_a_base
    assert up_to(only_a_base, 1) is None


def test_where_nothing_has_arrived_nothing_can_be_restored() -> None:
    assert leading_to([], None) is None
    assert leading_to([], NOON) is None
