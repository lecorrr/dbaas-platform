from collections.abc import Callable
from contextlib import suppress

import pytest
from unit.archiver.fakes import NOON, SECOND, Pod, assert_everything_delivered_can_be_restored

from dbaas_archiver.store import StoreError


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


def test_after_a_busy_time_one_session_is_left(new_pod: Callable[..., Pod], monkeypatch: pytest.MonkeyPatch) -> None:
    """Redis has begun a third log before all of the first one was sent. Each session takes up the disk, and is sent."""
    monkeypatch.setattr("dbaas_archiver.session.PIECE_BYTES", 400)
    pod = new_pod(most_held_bytes=10**6)
    pod.round()
    pod.round()
    for _ in range(3):
        pod.redis.write(300)
        pod.redis.rewrite()
        pod.round(seconds=1)
    for _ in range(40):
        pod.round()
    before = len(pod.store.files("log"))
    pod.redis.write()
    pod.round()
    assert len(pod.store.files("log")) == before + 1
    assert pod.archiver.held_bytes == 0
    assert pod.archiver.comparable == pod.archiver.delivered[-1].session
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
