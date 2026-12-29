from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from dbaas_lab.customer import CONFIRMED, FAILED, OK
from dbaas_lab.verdict import Note, Restored, Verdict, in_words, restored, verdict


def test_a_verdict() -> None:
    notes = [
        Note("a", CONFIRMED, 10.0),
        Note("b", OK, 10.5),
        Note("c", FAILED, 11.0),
        Note("e", CONFIRMED, 25.5),
        # Another program, which came back a little earlier.
        Note("d", CONFIRMED, 25.0),
        Note("f", CONFIRMED, 26.0),
    ]
    result = verdict(notes, {"a", "c", "d", "f"})
    assert result.nobody_could_write_s == 15.0
    assert (result.confirmed, result.confirmed_lost) == (4, 1)
    assert (result.ok, result.ok_lost) == (5, 2)


NOTES = st.lists(
    st.builds(Note, st.integers(0, 50).map(str), st.sampled_from([CONFIRMED, OK, FAILED]), st.floats(0, 1000)),
    unique_by=lambda note: note.key,
)


@given(NOTES, st.sets(st.integers(0, 50).map(str)))
def test_only_what_was_promised_can_be_lost(notes: list[Note], found: set[str]) -> None:
    result = verdict(notes, found)
    promised = {note.key: note.answer for note in notes if note.answer != FAILED}
    assert result.ok == len(promised)
    assert result.ok_lost == sum(key not in found for key in promised)
    assert result.confirmed_lost == sum(key not in found for key, answer in promised.items() if answer == CONFIRMED)


@pytest.mark.parametrize("notes", [[], [Note("a", CONFIRMED, 1.0)], [Note("a", OK, 1.0), Note("b", OK, 2.0)]])
def test_without_two_confirmed_writes_nobody_ever_could(notes: list[Note]) -> None:
    assert verdict(notes, set()).nobody_could_write_s == float("inf")


BEFORE = [
    Note("a", CONFIRMED, 10.0),
    Note("d", CONFIRMED, 90.0),
    # Another program, which wrote at the same time.
    Note("b", CONFIRMED, 20.0),
    Note("c", CONFIRMED, 85.5),
    # Nobody has promised anything about these.
    Note("e", OK, 91.0),
    Note("f", FAILED, 92.0),
]


@pytest.mark.parametrize(
    ("found", "lost", "missing_s"),
    [
        ({"a", "b", "c", "d"}, 0, 0.0),
        ({"a", "b", "c", "d", "e", "f", "from after the loss"}, 0, 0.0),
        ({"a", "b", "c"}, 1, 5.0),
        ({"a", "b"}, 2, 9.5),
        ({"a", "c", "d"}, 1, 75.0),
        (set(), 4, 85.0),
    ],
    ids=["all", "more", "the last one", "the last seconds", "a hole in the log", "nothing"],
)
def test_what_is_missing_counts_from_the_first_write_that_is_not_there(
    found: set[str], lost: int, missing_s: float
) -> None:
    result = restored(BEFORE, found, lost_at=95.0, back_at=295.0, may_miss_s=9.5)
    assert result == Restored(200.0, confirmed=4, confirmed_lost=lost, missing_s=missing_s, may_miss_s=9.5)
    assert result.is_as_promised == (missing_s <= 9.5)


def test_the_words_for_it() -> None:
    kept = Verdict(17.04, confirmed=1024, confirmed_lost=0, ok=1024, ok_lost=0)
    back = Restored(189.6, confirmed=3604, confirmed_lost=1731, missing_s=57.94, may_miss_s=70)
    assert in_words({"postgresql": kept, "redis": replace(kept, ok=1030, ok_lost=2)}).splitlines() == [
        "",
        "postgresql",
        "  nobody could write for 17.0 s",
        "  0 of 1,024 confirmed writes are lost",
        "",
        "redis",
        "  nobody could write for 17.0 s",
        "  0 of 1,024 confirmed writes are lost",
        "  2 of 6 writes are lost that had an OK, but no second server",
    ]
    assert in_words({"postgresql": back, "redis": replace(back, confirmed_lost=0, missing_s=0)}).splitlines() == [
        "",
        "postgresql",
        "  back after 190 s",
        "  1,731 of 3,604 confirmed writes are missing, those of the last 57.9 s; 70 s may be missing",
        "",
        "redis",
        "  back after 190 s",
        "  0 of 3,604 confirmed writes are missing",
    ]
