from collections.abc import Callable
from dataclasses import replace

import pytest
from unit.archiver.fakes import ARCHIVE, NOON, SECOND, Pod, assert_everything_delivered_can_be_restored

from dbaas_archiver.store import StoreError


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


def test_a_new_primary_vouches_for_no_moment_before_it_was_the_primary(pod: Pod) -> None:
    pod.redis.become_replica()
    pod.redis.write(3)
    pod.round()
    pod.redis.state = replace(pod.redis.state, is_primary=True)
    pod.round()
    pod.round()
    assert pod.archiver.delivered[-1].first == NOON + 10 * SECOND
    assert_everything_delivered_can_be_restored(pod)


def test_a_primary_whose_files_are_still_the_old_ones_vouches_for_nothing(pod: Pod) -> None:
    """After a full copy they are, until the first rewrite has ended."""
    pod.redis.write()
    pod.round()
    pod.redis.take_over_too_early()
    for _ in range(5):
        pod.redis.write()
        pod.round()
    assert pod.archiver.delivered == []
    pod.redis.finish_rewrite()
    for _ in range(3):
        pod.redis.write()
        pod.round()
    (delivered,) = pod.archiver.delivered
    assert (delivered.first, delivered.last) == (NOON + 10 * SECOND, NOON + 42 * SECOND)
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


def test_a_primary_that_cannot_write_its_log_vouches_only_for_the_time_before(pod: Pod) -> None:
    for _ in range(3):
        pod.redis.write()
        pod.round()
    before = pod.archiver.delivered
    pod.redis.fill_disk()
    for _ in range(3):
        pod.round()
    assert pod.archiver.delivered == before
    pod.redis.make_room()
    pod.round()
    assert pod.archiver.delivered[-1].last == pod.redis.now - 3 * SECOND
    assert_everything_delivered_can_be_restored(pod)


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
