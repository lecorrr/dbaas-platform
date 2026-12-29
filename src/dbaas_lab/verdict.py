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
    """After something broke, and the other servers went on."""

    # The longest time in which no customer had a write confirmed.
    nobody_could_write_s: float
    confirmed: int
    confirmed_lost: int
    # Redis answers OK before a second server has the write. These are all writes with that answer.
    ok: int
    ok_lost: int

    @property
    def is_as_promised(self) -> bool:
        return self.confirmed > 0 and self.confirmed_lost == 0

    def in_words(self) -> list[str]:
        lines = [
            f"nobody could write for {self.nobody_could_write_s:.1f} s",
            f"{self.confirmed_lost} of {self.confirmed:,} confirmed writes are lost",
        ]
        if self.ok > self.confirmed:
            unconfirmed, lost = self.ok - self.confirmed, self.ok_lost - self.confirmed_lost
            lines.append(f"{lost} of {unconfirmed:,} writes are lost that had an OK, but no second server")
        return lines


@dataclass(frozen=True)
class Restored:
    """After something was lost, and only the second site had it."""

    # From the loss until customers could use the database again.
    back_after_s: float
    confirmed: int
    confirmed_lost: int
    # From the first confirmed write that is missing until the loss.
    missing_s: float
    may_miss_s: float

    @property
    def is_as_promised(self) -> bool:
        return self.confirmed > 0 and self.missing_s <= self.may_miss_s

    def in_words(self) -> list[str]:
        missing = f"{self.confirmed_lost:,} of {self.confirmed:,} confirmed writes are missing"
        if self.confirmed_lost:
            missing += f", those of the last {self.missing_s:.1f} s; {self.may_miss_s:.0f} s may be missing"
        return [f"back after {self.back_after_s:.0f} s", missing]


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


def restored(notes: Iterable[Note], found: Set[str], *, lost_at: float, back_at: float, may_miss_s: float) -> Restored:
    """The notes are those from before the loss, and `found` is what came back."""
    confirmed = [note for note in notes if note.answer == CONFIRMED]
    missing = [note.at for note in confirmed if note.key not in found]
    return Restored(
        back_after_s=back_at - lost_at,
        confirmed=len(confirmed),
        confirmed_lost=len(missing),
        missing_s=lost_at - min(missing, default=lost_at),
        may_miss_s=may_miss_s,
    )


def in_words(results: Mapping[str, Verdict | Restored]) -> str:
    """What a drill has shown for each engine."""
    return "\n".join(
        line for engine, each in results.items() for line in ["", engine, *(f"  {line}" for line in each.in_words())]
    )
