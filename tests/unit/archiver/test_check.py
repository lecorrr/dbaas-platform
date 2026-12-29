from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from unit.archiver.fakes import ARCHIVE, Pod, replayed

from dbaas_archiver import aof, check
from dbaas_archiver.fetching import NothingThereError


@pytest.fixture
def pod(tmp_path: Path) -> Iterator[Pod]:
    (tmp_path / "primary").mkdir()
    with Pod(tmp_path / "primary") as pod:
        for _ in range(5):
            pod.redis.write(3)
            pod.round()
        yield pod


@pytest.fixture
def data(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path / "data"


def writes_in(folder: Path) -> int:
    """After Redis has read its files."""
    files = aof.find(folder)
    (log,) = files.log.values()
    return replayed((files.folder / files.base).read_bytes(), (files.folder / log).read_bytes(), None)


def rewrite(pod: Pod) -> None:
    """The write that comes while Redis is at it is not in the new base."""
    pod.redis.begin_rewrite()
    pod.redis.write()
    pod.redis.finish_rewrite()
    for _ in range(3):
        pod.round()
        pod.redis.write(2)


def test_a_base_and_the_one_before_it_with_its_log_lead_to_the_same(pod: Pod, data: Path) -> None:
    assert pod.archiver.comparable == ""
    comparable = {}
    for _ in range(6):
        pod.redis.write(4)
        expected = len(pod.redis.confirmed)
        rewrite(pod)
        comparable[pod.archiver.comparable] = expected
    assert len(comparable) == 6
    for session, expected in comparable.items():
        (data / session).mkdir()
        check.fetch(pod.store, ARCHIVE, session, data / session)
        assert {each.name: writes_in(each) for each in (data / session).iterdir()} == {
            "by-itself": expected,
            "with-the-log": expected,
        }


def test_what_has_not_arrived_can_be_compared_with_nothing(pod: Pod) -> None:
    pod.redis.rewrite()
    pod.round()
    assert pod.archiver.comparable == ""
    pod.round()
    assert pod.archiver.comparable == pod.archiver.delivered[1].session


def _lose_a_piece_of_the_log(pod: Pod) -> None:
    names = [name for name in pod.store.names(ARCHIVE) if "/log-" in name]
    del pod.store.contents[names[1]]


def _lose_the_former_base(pod: Pod) -> None:
    del pod.store.contents[next(name for name in pod.store.names(ARCHIVE) if "/base-" in name)]


@pytest.mark.parametrize("lose", [_lose_a_piece_of_the_log, _lose_the_former_base])
def test_a_log_that_is_not_whole_is_noticed(pod: Pod, data: Path, lose: Callable[[Pod], None]) -> None:
    rewrite(pod)
    lose(pod)
    session = pod.archiver.comparable
    with pytest.raises(NothingThereError, match=f"^the second site has no log up to the base of {session}$"):
        check.fetch(pod.store, ARCHIVE, session, data)


def test_a_first_base_has_nothing_to_be_compared_with(pod: Pod, data: Path) -> None:
    (session,) = (each.session for each in pod.archiver.delivered)
    with pytest.raises(NothingThereError, match=f"^the second site has no log up to the base of {session}$"):
        check.fetch(pod.store, ARCHIVE, session, data)


def test_a_base_that_is_not_there_is_noticed(pod: Pod, data: Path) -> None:
    session = "20261201T120000000000Z-carts-1"
    with pytest.raises(NothingThereError, match=f"^the second site has no base of {session}$"):
        check.fetch(pod.store, ARCHIVE, session, data)


def test_the_last_words_of_the_program_say_why_it_has_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """There is no key to the second site here."""
    settings = {"ARCHIVE": ARCHIVE, "SESSION": "one", "BUCKET": "shop", "SECOND_SITE_URL": "https://127.0.0.1:1"}
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit) as stopped:
        check.main()
    assert stopped.value.code == f"{ARCHIVE}: [Errno 2] No such file or directory: '/second-site/id'"
