from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings
from hypothesis import strategies as st
from unit.archiver.fakes import Pod, assert_everything_delivered_can_be_restored, writes_until

from dbaas_archiver.archiver import Delivered
from dbaas_archiver.store import StoreError


def _finish(pod: Pod) -> None:
    pod.redis.make_room()
    if pod.is_rewriting:
        pod.redis.finish_rewrite()
        pod.is_rewriting = False


def _begin(pod: Pod) -> None:
    pod.redis.make_room()
    if not pod.is_rewriting:
        pod.redis.begin_rewrite()
        pod.is_rewriting = True


def _take_over_too_early(pod: Pod) -> None:
    _finish(pod)
    pod.redis.take_over_too_early()
    pod.is_rewriting = True


def _restart(pod: Pod) -> None:
    # A Redis that starts knows nothing of a rewrite that has not ended.
    _finish(pod)
    pod.redis.restart()


ACTIONS: dict[str, Callable[[Pod], None]] = {
    "write": lambda pod: pod.redis.write(3),
    "begin a rewrite": _begin,
    "finish it": _finish,
    "take over too early": _take_over_too_early,
    "the disk is full": lambda pod: pod.redis.fill_disk(),
    "there is room again": lambda pod: pod.redis.make_room(),
    "restart Redis": _restart,
    "restart the program": Pod.restart_archiver,
    "the store goes away": lambda pod: setattr(pod.store, "is_away", True),
    "the store does not answer": lambda pod: setattr(pod.store, "is_silent", True),
    "the store is back": lambda pod: vars(pod.store).update(is_away=False, is_silent=False),
    "a base arrives": lambda pod: pod.uploads.work(),
    "a cut": lambda pod: setattr(pod.redis, "state", replace(pod.redis.state, lag_seconds=20)),
    "no cut": lambda pod: setattr(pod.redis, "state", replace(pod.redis.state, lag_seconds=1)),
}


@settings(max_examples=500, deadline=None)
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
