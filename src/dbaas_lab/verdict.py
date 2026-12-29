"""What a drill has shown: how long nobody could write, and which writes are gone."""

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from itertools import pairwise

from dbaas_lab.customer import CONFIRMED, OK


@dataclass(frozen=True)
class Note:
    """What a customer's program wrote down about one write."""

    key: str
    answer: str
    at: float


@dataclass(frozen=True)
class Verdict:
    # The longest time in which no customer had a write confirmed.
    nobody_could_write_s: float
    confirmed: int
    confirmed_lost: int
    # Redis answers OK before a second server has the write. These are all writes with that answer.
    ok: int
    ok_lost: int


def verdict(notes: Iterable[Note], found: Set[str]) -> Verdict:
    """`found` is what the database has at the end."""
    notes = list(notes)
    confirmed = {note.key for note in notes if note.answer == CONFIRMED}
    ok = confirmed | {note.key for note in notes if note.answer == OK}
    times = sorted(note.at for note in notes if note.answer == CONFIRMED)
    return Verdict(
        nobody_could_write_s=max((later - earlier for earlier, later in pairwise(times)), default=float("inf")),
        confirmed=len(confirmed),
        confirmed_lost=len(confirmed - found),
        ok=len(ok),
        ok_lost=len(ok - found),
    )


def in_words(verdicts: Mapping[str, Verdict]) -> str:
    """What a drill has shown for each engine."""
    lines = []
    for engine, each in verdicts.items():
        lines += [
            "",
            engine,
            f"  nobody could write for {each.nobody_could_write_s:.1f} s",
            f"  {each.confirmed_lost} of {each.confirmed:,} confirmed writes are lost",
        ]
        if each.ok > each.confirmed:
            unconfirmed, lost = each.ok - each.confirmed, each.ok_lost - each.confirmed_lost
            lines.append(f"  {lost} of {unconfirmed:,} writes are lost that had an OK, but no second server")
    return "\n".join(lines)
