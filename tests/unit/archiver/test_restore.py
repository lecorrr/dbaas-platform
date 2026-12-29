import gzip
import re
from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import BinaryIO

import pytest
from unit.archiver.fakes import ARCHIVE, NOON, FakeStore, Pod, replayed, snapshot

from dbaas_archiver import aof, restore
from dbaas_archiver.fetching import NothingThereError
from dbaas_archiver.layout import Folder
from dbaas_archiver.store import StoreError

SECOND = timedelta(seconds=1)


@pytest.fixture
def pod(tmp_path: Path) -> Iterator[Pod]:
    """One whose log has arrived in many pieces, and which has three bases."""
    (tmp_path / "primary").mkdir()
    with Pod(tmp_path / "primary") as pod:
        for number in range(60):
            if number in (20, 40):
                pod.redis.rewrite()
            # Now and then nobody writes for a while.
            pod.redis.write(0 if number % 10 > 6 else 2)
            pod.round()
        yield pod


@pytest.fixture
def data(tmp_path: Path) -> Path:
    """The disk of the new server."""
    (tmp_path / "data").mkdir()
    return tmp_path / "data"


def writes_in(data: Path, moment: datetime | None) -> int:
    """After Redis has read its files, and with a log that was cut at that second."""
    files = aof.find(data / "restored")
    (log,) = files.log.values()
    return replayed((files.folder / files.base).read_bytes(), (files.folder / log).read_bytes(), moment)


def test_the_files_of_redis_come_back_for_any_moment(pod: Pod, tmp_path: Path) -> None:
    moments = [each.first + number * 7 * SECOND for each in pod.archiver.delivered for number in range(14)]
    known = [moment for moment in moments if pod.store.restored(moment) is not None]
    assert len(known) > 30
    for number, moment in enumerate(known):
        data = tmp_path / str(number)
        data.mkdir()
        restore.fetch(pod.store, ARCHIVE, moment, data)
        assert writes_in(data, moment) == pod.store.restored(moment)
        assert (data / "restored" / "until").read_text() == f"{int(moment.timestamp())}\n"
        assert [each.name for each in data.iterdir()] == ["restored"]


def test_without_a_moment_everything_comes_back(pod: Pod, data: Path) -> None:
    restore.fetch(pod.store, ARCHIVE, None, data)
    assert writes_in(data, None) == len(pod.redis.confirmed)
    assert not (data / "restored" / "until").exists()


def test_a_log_that_begins_later_is_left_out(pod: Pod, data: Path) -> None:
    """redis-check-aof takes it for a mistake if nothing is left of a log."""
    pod.redis.rewrite()
    for _ in range(3):
        pod.round()
    quiet = pod.redis.now - 5 * SECOND
    pod.redis.now += 10 * SECOND
    pod.redis.write(3)
    pod.round()
    pod.round()
    restore.fetch(pod.store, ARCHIVE, quiet, data)
    assert writes_in(data, quiet) == len(pod.redis.confirmed) - 3
    assert (data / "restored" / "appendonly.aof.1.incr.aof").read_bytes() == b""


@pytest.mark.parametrize(
    ("moment", "message"),
    [
        (NOON, "the second site has nothing of carts-0a1b2c3d for 2026-12-01T12:00:00Z"),
        (None, "the second site has nothing of carts-0a1b2c3d"),
    ],
)
def test_what_is_not_there_is_an_error(data: Path, moment: datetime | None, message: str) -> None:
    with pytest.raises(NothingThereError) as caught:
        restore.fetch(FakeStore(), ARCHIVE, moment, data)
    assert str(caught.value) == message
    assert list(data.iterdir()) == []


@pytest.mark.parametrize("left", range(1, 16))
def test_a_log_does_not_end_within_a_time(data: Path, left: int) -> None:
    """Redis' own tool calls such a log valid, and then Redis appends the next write to that line."""
    writes, half = b"#TS:1796126400\r\n1\n", b"#TS:1796126401\r\n"[:left]
    store, folder = FakeStore(), Folder(ARCHIVE, "a-session")
    store.contents[folder.base(NOON)] = snapshot(NOON, 0)
    store.contents[folder.piece(0, len(writes), NOON)] = gzip.compress(writes)
    store.contents[folder.piece(len(writes), len(writes + half), None)] = gzip.compress(half)
    restore.fetch(store, ARCHIVE, None, data)
    assert (data / "restored" / "appendonly.aof.1.incr.aof").read_bytes() == writes


def test_a_piece_that_is_too_short_is_an_error(pod: Pod, data: Path) -> None:
    name = next(name for name in pod.store.names(ARCHIVE) if re.search(r"log-0{12}-0*[1-9]", name))
    pod.store.contents[name] = gzip.compress(b"")
    with pytest.raises(StoreError, match=re.escape(f"{name}: 0 bytes")):
        restore.fetch(pod.store, ARCHIVE, pod.archiver.delivered[0].first + 20 * SECOND, data)


class KilledError(BaseException):
    """The program is gone. Not an Exception, so that no handler takes it for a failed request."""


class KilledAfter(FakeStore):
    """The n-th file arrives, and after that nothing does."""

    def __init__(self, contents: dict[str, bytes], fetches: int) -> None:
        super().__init__()
        self.contents = contents
        self._left = fetches

    def fetch(self, name: str, into: BinaryIO) -> Mapping[str, str]:
        notes = super().fetch(name, into)
        self._left -= 1
        if self._left == 0:
            raise KilledError
        return notes


def test_wherever_it_is_killed_the_next_start_restores_the_same(pod: Pod, data: Path) -> None:
    moment = pod.archiver.delivered[-1].last
    survived = False
    for fetches in range(1, 100):
        try:
            restore.fetch(KilledAfter(pod.store.contents, fetches), ARCHIVE, moment, data)
        except KilledError:
            # Redis would take a part of the data for all of it.
            assert [each.name for each in data.iterdir()] == ["restoring"]
        else:
            survived = True
            break
    assert survived
    assert writes_in(data, moment) == pod.store.restored(moment)


@pytest.mark.parametrize(
    ("server", "there", "needed"),
    [
        ("carts-0", None, True),
        ("carts-1", None, False),
        ("carts-2", None, False),
        ("carts-0", "data/appendonlydir", False),
        ("carts-0", "data/restored", False),
        ("carts-0", "data/restoring", True),
        ("carts-0", "platform/initialised", False),
    ],
)
def test_only_the_first_server_of_a_new_database_begins_with_it(
    tmp_path: Path, server: str, there: str | None, needed: bool
) -> None:
    if there:
        (tmp_path / there).mkdir(parents=True)
    assert restore.is_needed(server, tmp_path / "data", tmp_path / "platform") == needed


def test_kubernetes_hears_why_it_has_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore, "TERMINATION_LOG", tmp_path / "termination-log")
    settings = {
        "SERVER": "carts-0",
        "SECOND_SITE_URL": "https://127.0.0.1:9",
        "BUCKET": "shop",
        "RESTORE_FROM": ARCHIVE,
        "RESTORE_UNTIL": "2026-12-01T12:00:00+00:00",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as stopped:
        restore.main()
    message = (tmp_path / "termination-log").read_text()
    assert message.startswith(f"{ARCHIVE}: ")
    assert stopped.value.code == message
