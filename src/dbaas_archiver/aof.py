"""How Redis keeps its data on the disk: a snapshot, which it calls the base, and the log of everything since then.

From time to time it rewrites them: it makes a new base and goes on with the log in one more file. Then it deletes what
the new base stands for.
"""

import os
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

MANIFEST = "appendonly.aof.manifest"
# In the first bytes of a snapshot: a field with a name of five letters, and a number of four bytes.
_CREATED = re.compile(rb"\xfa\x05ctime\xc2(.{4})", re.DOTALL)


class NoFilesError(Exception):
    """Redis has not written them yet, or has just replaced them."""


class MissedError(Exception):
    """A file of the log has come and gone, and nobody has read it."""


@dataclass(frozen=True)
class Files:
    folder: Path
    base: str
    # The name of each file, by its number. The numbers have no gaps.
    log: Mapping[int, str]


def find(folder: Path) -> Files:
    """A line of the manifest is: file NAME seq NUMBER type TYPE. The type is b for the base, i for the log."""
    try:
        lines = (folder / MANIFEST).read_text().splitlines()
    except FileNotFoundError as error:
        raise NoFilesError(f"there is no {MANIFEST}") from error
    found: dict[str, dict[int, str]] = {"b": {}, "i": {}, "h": {}}
    for line in lines:
        if line and not line.startswith("#"):
            fields = line.split()
            described = dict(zip(fields[::2], fields[1::2], strict=True))
            found[described["type"]][int(described["seq"])] = described["file"]
    if not found["b"] or not found["i"]:
        raise NoFilesError("there is no base yet, or no log")
    (base,) = found["b"].values()
    return Files(folder, base, dict(sorted(found["i"].items())))


def open_all(folder: Path, names: Iterable[str]) -> list[BinaryIO]:
    """All of them or none."""
    opened: list[BinaryIO] = []
    try:
        for name in names:
            opened.append((folder / name).open("rb"))  # noqa: PERF401 - those before the missing one have to be closed
    except FileNotFoundError as error:
        for file in opened:
            file.close()
        raise NoFilesError(f"{error.filename} is gone") from error
    return opened


def created(base: BinaryIO) -> datetime:
    """The second in which it was made. What was written later in that second is in the log."""
    base.seek(0)
    found = _CREATED.search(base.read(256))
    if found is None:
        raise ValueError(f"{base.name} does not say when it was made")
    return datetime.fromtimestamp(int.from_bytes(found[1], "little"), UTC)


def held_bytes(file: BinaryIO) -> int:
    """What the disk would get back if this file was closed. Redis has deleted it then."""
    stat = os.fstat(file.fileno())
    return 0 if stat.st_nlink else stat.st_size


class Log:
    """The log as one stream, over all of its files.

    It holds them open, and so reads them to the end even if Redis has deleted them meanwhile.
    """

    def __init__(self, files: Files, opened: Iterable[BinaryIO]) -> None:
        self._open = dict(zip(files.log, opened, strict=True))
        # How much of each file was read.
        self._read: Counter[int] = Counter()

    @property
    def held_bytes(self) -> int:
        return sum(held_bytes(file) for file in self._open.values())

    def follow(self, files: Files) -> None:
        """Takes note of what Redis has begun since."""
        newest = max(self._open)
        new = [number for number in files.log if number > newest]
        if new and new[0] != newest + 1:
            raise MissedError(f"file {newest + 1} of the log has come and gone")
        self._open |= dict(zip(new, open_all(files.folder, [files.log[number] for number in new]), strict=True))

    def read(self, most: int) -> bytes:
        """What is new. Less than `most` means that this is all."""
        content = b""
        while len(content) < most:
            number = min(self._open)
            new = self._open[number].read(most - len(content))
            self._read[number] += len(new)
            content += new
            if len(content) < most:
                if len(self._open) == 1:
                    break
                # Redis has begun the next one, so this one is complete.
                self._open.pop(number).close()
        return content

    def position(self, number: int) -> int:
        """Where in the stream a file begins."""
        unread = {each: os.fstat(file.fileno()).st_size for each, file in self._open.items()}
        return sum(size for each, size in (self._read | unread).items() if each < number)

    def close(self) -> None:
        for file in self._open.values():
            file.close()
