"""What the notes of the customers' programs say, and what they do not."""

import pytest

from dbaas_lab import writers
from dbaas_lab.customer import CONFIRMED, FAILED, OK
from dbaas_lab.shell import LabError
from dbaas_lab.verdict import Note
from dbaas_lab.writers import parse_log

NOW = 100.0
EVERY_HALF_SECOND = [NOW - 5 + 0.5 * number for number in range(11)]


def notes(*times: float, answer: str = CONFIRMED) -> list[Note]:
    return [Note(str(at), answer, at) for at in times]


def test_steady_means_five_seconds_without_a_pause() -> None:
    assert writers._is_steady(notes(*EVERY_HALF_SECOND), NOW)
    # Several customers, whose notes come one after the other.
    assert writers._is_steady(notes(*reversed(EVERY_HALF_SECOND)), NOW)


@pytest.mark.parametrize(
    "noted",
    [
        [],
        notes(*(at for at in EVERY_HALF_SECOND if at != 97.0)),
        notes(*EVERY_HALF_SECOND[:-2]),
        notes(*EVERY_HALF_SECOND[2:]),
        notes(*EVERY_HALF_SECOND, answer=OK),
        notes(*EVERY_HALF_SECOND, answer=FAILED),
    ],
    ids=["nothing", "a pause", "silent since a second", "only just begun", "not confirmed", "errors"],
)
def test_not_steady(noted: list[Note]) -> None:
    assert not writers._is_steady(noted, NOW)


def line(text: str, stream: str = "stdout") -> str:
    return f"2026-12-28T18:28:25.268043Z {stream} F {text}"


NOTED = line('{"key": "a-1", "answer": "confirmed", "at": 1.5}')


def test_the_notes_of_a_program_that_was_started_twice() -> None:
    second = line('{"key": "b-1", "answer": "failed", "error": "OSError: gone", "at": 9.5}')
    assert parse_log(f"{NOTED}\n\n{second}\n\n") == [Note("a-1", CONFIRMED, 1.5), Note("b-1", FAILED, 9.5)]


@pytest.mark.parametrize("length", range(len(NOTED)))
def test_half_a_line_is_no_note(length: int) -> None:
    assert parse_log(f"{NOTED}\n{NOTED[:length]}\n") == [Note("a-1", CONFIRMED, 1.5)]


def test_a_program_that_crashed_is_no_witness() -> None:
    crash = [line("Traceback (most recent call last):", "stderr"), line("KeyError: 'x'", "stderr")]
    with pytest.raises(LabError, match="not complete: KeyError: 'x'"):
        parse_log("\n".join([NOTED, *crash]))
