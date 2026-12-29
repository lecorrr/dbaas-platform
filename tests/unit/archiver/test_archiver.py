from collections.abc import Callable, Iterator
from contextlib import ExitStack, suppress
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given
from hypothesis import strategies as st
from unit.archiver.fakes import ARCHIVE, NOON, Pod

from dbaas_archiver.archiver import Delivered
from dbaas_archiver.store import StoreError

SECOND = timedelta(seconds=1)


@pytest.fixture
def new_pod(tmp_path: Path) -> Iterator[Callable[..., Pod]]:
    with ExitStack() as pods:
        yield lambda **settings: pods.enter_context(Pod(tmp_path, **settings))


@pytest.fixture
def pod(new_pod: Callable[..., Pod]) -> Pod:
    return new_pod()


def writes_until(pod: Pod, moment: datetime) -> int:
    """How many were confirmed until the end of that second."""
    return sum(each.replace(microsecond=0) <= moment for each in pod.redis.confirmed)


def assert_everything_delivered_can_be_restored(pod: Pod) -> None:
    for each in pod.archiver.delivered:
        moment = each.first
        while moment <= each.last:
            assert pod.store.restored(moment) == writes_until(pod, moment), f"{moment} of {each}"
            moment += SECOND


def test_every_second_can_be_restored_that_it_has_delivered(pod: Pod) -> None:
    for _ in range(4):
        pod.redis.write(3)
        pod.round()
    (delivered,) = pod.archiver.delivered
    assert (delivered.first, delivered.last) == (NOON + 5 * SECOND, NOON + 17 * SECOND)
    assert_everything_delivered_can_be_restored(pod)


def test_the_base_arrives_as_it_is_in_the_folder_of_the_archive(pod: Pod) -> None:
    pod.round()
    ((name, content),) = ((name, content) for name, content in pod.store.contents.items() if "/base-" in name)
    assert name.startswith(f"{ARCHIVE}/")
    assert content == (pod.redis.folder / "appendonly.aof.1.base.rdb").read_bytes()


def test_a_moment_that_may_still_be_on_its_way_to_the_disk_is_not_delivered_yet(pod: Pod) -> None:
    pod.round()
    pod.round()
    assert pod.archiver.delivered[-1].last == pod.redis.now - 3 * SECOND


def test_the_first_second_is_delivered_as_soon_as_a_replica_has_it(pod: Pod) -> None:
    pod.round()
    began = pod.redis.now
    pod.redis.state = replace(pod.redis.state, lag_seconds=4)
    pod.round()
    assert [(each.first, each.last) for each in pod.archiver.delivered] == [(began, began)]


def test_nothing_is_delivered_before_the_base_is_there(pod: Pod) -> None:
    for _ in range(3):
        pod.redis.now += 5 * SECOND
        pod.archiver.round()
    assert pod.archiver.delivered == []
    assert len(pod.store.files("log")) == 1
    assert pod.store.files("base") == []
    pod.uploads.work()
    pod.round()
    assert len(pod.archiver.delivered) == 1


def test_a_replica_sends_nothing(pod: Pod) -> None:
    pod.redis.become_replica()
    pod.redis.write()
    pod.round()
    assert pod.store.contents == {}
    assert pod.archiver.is_done


def test_a_database_that_nobody_writes_to_is_delivered_until_half_a_minute_ago(pod: Pod) -> None:
    pod.redis.write()
    for _ in range(20):
        pod.round()
        assert_everything_delivered_can_be_restored(pod)
    assert pod.redis.now - pod.archiver.delivered[-1].last < 40 * SECOND
    assert len(pod.store.files("log")) == 5


def test_the_last_write_before_a_silence_can_be_restored_with_the_next_piece(pod: Pod) -> None:
    for _ in range(10):
        pod.round()
    pod.round(seconds=4)
    pod.redis.write()
    written = pod.redis.now
    pod.round(seconds=1)
    assert pod.archiver.delivered[-1].last < written
    pod.round()
    assert pod.archiver.delivered[-1].last >= written
    assert_everything_delivered_can_be_restored(pod)


def test_a_new_base_begins_a_new_session_which_covers_the_time_since_the_old_one(pod: Pod) -> None:
    for _ in range(2):
        pod.redis.write()
        pod.round()
    pod.redis.write()
    pod.redis.rewrite()
    for _ in range(4):
        pod.redis.write()
        pod.round()
    first, second = pod.archiver.delivered
    assert first.last >= second.first == NOON + 10 * SECOND
    assert len(pod.store.files("base")) == 2
    assert_everything_delivered_can_be_restored(pod)


def test_the_new_base_says_which_part_of_the_log_it_stands_for(pod: Pod) -> None:
    pod.redis.write()
    pod.round()
    pod.round()
    pod.redis.write(4)
    pod.redis.rewrite()
    pod.redis.write(5)
    pod.round()
    first, second = (name for name in pod.store.contents if "/base-" in name)
    # What Redis has written: twice a time, and the numbers 1 to 5.
    follows = {"follows": pod.archiver.delivered[0].session, "follows-bytes": str(2 * 15 + 5 * 2)}
    assert [pod.store.notes[name] for name in (first, second)] == [{}, follows]


def test_the_old_session_goes_on_until_the_new_base_is_there(pod: Pod) -> None:
    pod.round()
    pod.round()
    pod.redis.rewrite()
    for _ in range(5):
        pod.redis.write()
        pod.redis.now += 5 * SECOND
        pod.archiver.round()
    (delivered,) = pod.archiver.delivered
    assert delivered.last == pod.redis.now - 3 * SECOND
    assert_everything_delivered_can_be_restored(pod)


def test_bases_that_come_faster_than_they_can_be_sent_are_left_out(pod: Pod) -> None:
    pod.round()
    pod.round()
    for _ in range(5):
        pod.redis.write()
        pod.redis.rewrite()
        pod.redis.now += 5 * SECOND
        pod.archiver.round()
    pod.round()
    pod.round()
    assert len(pod.store.files("base")) == 2
    assert_everything_delivered_can_be_restored(pod)


def test_a_rewrite_that_nobody_has_seen_begins_a_new_session(pod: Pod) -> None:
    pod.redis.write()
    pod.round()
    pod.round()
    pod.redis.rewrite()
    pod.redis.write()
    pod.redis.rewrite()
    pod.redis.write()
    for _ in range(4):
        pod.round()
    assert len(pod.archiver.delivered) == 2
    assert_everything_delivered_can_be_restored(pod)


@pytest.mark.parametrize("change", ["Redis starts anew", "the program starts anew"])
def test_after_a_start_the_next_session_begins_with_the_same_base(pod: Pod, change: str) -> None:
    for _ in range(3):
        pod.redis.write()
        pod.round()
    if change == "Redis starts anew":
        pod.redis.restart()
    else:
        pod.restart_archiver()
    for _ in range(3):
        pod.redis.write()
        pod.round()
    bases = [content for name, content in pod.store.contents.items() if "/base-" in name]
    assert len(bases) == 2
    assert bases[0] == bases[1]
    # Nobody knows whether another server was the primary in between.
    assert pod.archiver.delivered[-1].first == NOON + 20 * SECOND
    assert_everything_delivered_can_be_restored(pod)


def test_a_new_primary_vouches_for_no_moment_before_it_was_the_primary(pod: Pod) -> None:
    pod.redis.become_replica()
    pod.redis.write(3)
    pod.round()
    pod.redis.state = replace(pod.redis.state, is_primary=True)
    pod.round()
    pod.round()
    assert pod.archiver.delivered[-1].first == NOON + 10 * SECOND
    assert_everything_delivered_can_be_restored(pod)


@pytest.mark.parametrize(("lag", "vouched"), [(0, 3), (1, 3), (2, 3), (3, 4), (60, 61)])
def test_a_primary_that_is_cut_off_vouches_only_for_the_time_before(pod: Pod, lag: int, vouched: int) -> None:
    for _ in range(30):
        pod.round()
    pod.redis.state = replace(pod.redis.state, lag_seconds=lag)
    pod.redis.write()
    before = pod.archiver.delivered[-1].last
    pod.round()
    assert pod.archiver.delivered[-1].last == max(before, pod.redis.now - vouched * SECOND)


def test_a_primary_without_replicas_vouches_for_nothing(pod: Pod) -> None:
    pod.redis.state = replace(pod.redis.state, lag_seconds=None)
    pod.redis.write()
    for _ in range(3):
        pod.round()
    assert pod.archiver.delivered == []
    assert pod.store.restored(None) is None


def test_a_database_with_one_server_needs_no_replica_for_that(new_pod: Callable[..., Pod]) -> None:
    pod = new_pod(has_replicas=False)
    pod.redis.state = replace(pod.redis.state, lag_seconds=None)
    for _ in range(3):
        pod.redis.write()
        pod.round()
    assert pod.archiver.delivered[-1].last == pod.redis.now - 3 * SECOND


def test_when_the_second_site_is_back_it_goes_on_where_it_has_stopped(pod: Pod) -> None:
    pod.redis.write()
    pod.round()
    pod.round()
    pod.store.is_away = True
    for _ in range(3):
        pod.redis.write()
        with pytest.raises(StoreError, match="nobody there"):
            pod.round()
    assert pod.archiver.delivered[-1].last == NOON + 7 * SECOND
    pod.store.is_away = False
    pod.round()
    pod.round()
    assert len(pod.store.files("base")) == 1
    assert pod.archiver.delivered[-1].last == pod.redis.now - 3 * SECOND
    assert_everything_delivered_can_be_restored(pod)


def test_a_piece_whose_arrival_nobody_has_confirmed_is_sent_again(pod: Pod) -> None:
    pod.round()
    pod.round()
    pod.store.is_silent = True
    pod.redis.write()
    with pytest.raises(StoreError, match="no answer"):
        pod.round()
    arrived = list(pod.store.contents)
    pod.redis.write()
    with pytest.raises(StoreError, match="no answer"):
        pod.round()
    assert list(pod.store.contents) == arrived
    pod.store.is_silent = False
    pod.round()
    pod.round()
    assert_everything_delivered_can_be_restored(pod)


def test_a_base_that_has_not_arrived_is_sent_again(pod: Pod) -> None:
    pod.redis.now += 5 * SECOND
    pod.archiver.round()
    pod.store.is_away = True
    pod.uploads.work()
    pod.store.is_away = False
    with pytest.raises(StoreError, match="nobody there"):
        pod.round()
    pod.round()
    pod.round()
    assert_everything_delivered_can_be_restored(pod)
    assert len(pod.archiver.delivered) == 1


def test_deleted_files_do_not_fill_the_disk_while_the_second_site_is_away(new_pod: Callable[..., Pod]) -> None:
    pod = new_pod(most_held_bytes=200)
    pod.round()
    pod.round()
    pod.store.is_away = True
    held = []
    for _ in range(12):
        pod.redis.write(10)
        pod.redis.rewrite()
        with pytest.raises(StoreError, match="nobody there"):
            pod.round()
        held.append(pod.archiver.held_bytes)
    assert max(held) <= 200 + 100
    assert held.count(0) >= 2
    pod.store.is_away = False
    for _ in range(4):
        pod.redis.write()
        pod.round()
    assert pod.archiver.delivered[-1].last == pod.redis.now - 3 * SECOND
    assert_everything_delivered_can_be_restored(pod)


def test_a_base_is_never_much_older_than_a_day(pod: Pod) -> None:
    pod.round()
    pod.redis.rewrite()
    for _ in range(23):
        pod.round(seconds=3600)
    assert pod.redis.rewrites == 0
    pod.round(seconds=3600)
    assert pod.redis.rewrites == 1
    for _ in range(4):
        pod.round(seconds=300)
    assert pod.redis.rewrites == 3
    pod.redis.rewrite()
    for _ in range(20):
        pod.round(seconds=3600)
    assert pod.redis.rewrites == 3


def test_what_the_first_base_can_be_compared_with_comes_soon_after_it(pod: Pod) -> None:
    for _ in range(10):
        pod.round(seconds=60)
    assert pod.redis.rewrites == 0
    pod.round(seconds=60)
    assert pod.redis.rewrites == 1
    pod.redis.rewrite()
    for _ in range(20):
        pod.round(seconds=3600)
    assert pod.redis.rewrites == 1
    # Another primary has another log.
    pod.redis.restart()
    for _ in range(12):
        pod.round(seconds=60)
    assert pod.redis.rewrites == 2


def test_no_base_is_asked_for_while_the_last_one_is_on_its_way(pod: Pod) -> None:
    for _ in range(50):
        pod.redis.now += 3600 * SECOND
        pod.archiver.round()
    assert pod.redis.rewrites == 0


def test_it_is_done_when_redis_has_ended_and_everything_was_sent(pod: Pod) -> None:
    pod.redis.write()
    pod.round()
    pod.round()
    assert not pod.archiver.is_done
    pod.redis.write(7)
    pod.redis.answers = False
    pod.round()
    assert pod.archiver.is_done
    assert pod.store.restored(None) == 8


def test_there_are_not_more_pieces_than_one_every_five_seconds(pod: Pod) -> None:
    for _ in range(60):
        pod.redis.write()
        pod.round(seconds=1)
    assert len(pod.store.files("log")) == 12
    assert_everything_delivered_can_be_restored(pod)


def test_a_long_log_arrives_piece_by_piece(pod: Pod, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dbaas_archiver.session.PIECE_BYTES", 40)
    pod.redis.write(50)
    pod.round()
    assert pod.archiver.has_more
    rounds = 0
    while pod.archiver.has_more:
        assert pod.archiver.delivered == []
        assert not pod.archiver.is_done
        pod.round(seconds=0.1)
        rounds += 1
    assert rounds == 3
    pod.round()
    assert_everything_delivered_can_be_restored(pod)


def _rewrite_twice(pod: Pod) -> None:
    pod.redis.rewrite()
    pod.redis.rewrite()


def _fill_the_disk(pod: Pod) -> None:
    pod.store.is_away = True
    pod.redis.write(500)
    pod.redis.rewrite()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda pod: pod.redis.rewrite(), "the next one has arrived"),
        (lambda pod: pod.redis.become_replica(), "Redis is a replica"),
        (lambda pod: pod.redis.restart(), "Redis has started anew"),
        (_rewrite_twice, "file 2 of the log has come and gone"),
        (_fill_the_disk, "too much of the disk is waiting to be sent"),
    ],
)
def test_it_says_which_session_begins_and_why_one_ends(
    pod: Pod, caplog: pytest.LogCaptureFixture, change: Callable[[Pod], None], reason: str
) -> None:
    caplog.set_level("INFO")
    for _ in range(2):
        pod.round()
    (session,) = (each.session for each in pod.archiver.delivered)
    assert caplog.messages == [f"{session} begins with appendonly.aof.1.base.rdb"]
    change(pod)
    for _ in range(3):
        pod.redis.write()
        with suppress(StoreError):
            pod.round()
    assert f"{session} ends: {reason}" in caplog.messages


def test_only_the_last_sessions_are_remembered(pod: Pod) -> None:
    for _ in range(60):
        pod.redis.rewrite()
        for _ in range(3):
            pod.redis.write()
            pod.round()
    assert len(pod.archiver.delivered) == 50
    assert pod.archiver.delivered[-1].last == pod.redis.now - 3 * SECOND


def _finish(pod: Pod) -> None:
    if pod.is_rewriting:
        pod.redis.finish_rewrite()
        pod.is_rewriting = False


def _begin(pod: Pod) -> None:
    if not pod.is_rewriting:
        pod.redis.begin_rewrite()
        pod.is_rewriting = True


def _restart(pod: Pod) -> None:
    # A Redis that starts knows nothing of a rewrite that has not ended.
    _finish(pod)
    pod.redis.restart()


ACTIONS: dict[str, Callable[[Pod], None]] = {
    "write": lambda pod: pod.redis.write(3),
    "begin a rewrite": _begin,
    "finish it": _finish,
    "restart Redis": _restart,
    "restart the program": Pod.restart_archiver,
    "the store goes away": lambda pod: setattr(pod.store, "is_away", True),
    "the store does not answer": lambda pod: setattr(pod.store, "is_silent", True),
    "the store is back": lambda pod: vars(pod.store).update(is_away=False, is_silent=False),
    "a base arrives": lambda pod: pod.uploads.work(),
    "a cut": lambda pod: setattr(pod.redis, "state", replace(pod.redis.state, lag_seconds=20)),
    "no cut": lambda pod: setattr(pod.redis, "state", replace(pod.redis.state, lag_seconds=1)),
}


@given(st.lists(st.tuples(st.sampled_from(sorted(ACTIONS)), st.sampled_from([0.4, 1, 5, 31])), max_size=40))
def test_whatever_happens_every_second_that_it_has_delivered_can_be_restored(steps: list[tuple[str, float]]) -> None:
    with TemporaryDirectory() as folder, Pod(Path(folder), most_held_bytes=120) as pod:
        delivered: list[Delivered] = []
        for action, seconds in steps:
            ACTIONS[action](pod)
            pod.redis.now += timedelta(seconds=seconds)
            with suppress(StoreError):
                pod.archiver.round()
            delivered += pod.archiver.delivered
        for each in delivered:
            assert pod.store.restored(each.first) == writes_until(pod, each.first)
            assert pod.store.restored(each.last) == writes_until(pod, each.last)
        assert_everything_delivered_can_be_restored(pod)
