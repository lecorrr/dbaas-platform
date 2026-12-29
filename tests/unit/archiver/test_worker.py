import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from threading import Event
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

import pytest
from unit.archiver.fakes import Pod

from dbaas_archiver import worker
from dbaas_archiver.worker import Worker


@pytest.fixture
def pod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Pod]:
    monkeypatch.setattr(worker, "_EVERY_SECONDS", 0)
    monkeypatch.setattr(worker, "_AT_THE_END_SECONDS", 0)
    pod = Pod(tmp_path)
    yield pod
    pod.close()
    pod.uploads.work()


def told_to_stop() -> Event:
    stopping = Event()
    stopping.set()
    return stopping


def report(program: Worker) -> dict[str, object]:
    content = program.report()
    assert content
    found: dict[str, object] = json.loads(content)
    return found


def test_beside_a_replica_it_stops_at_once(pod: Pod) -> None:
    pod.redis.become_replica()
    Worker(pod.archiver).run(told_to_stop())
    assert pod.store.contents == {}


def test_when_it_is_told_to_stop_it_waits_for_the_last_write(pod: Pod) -> None:
    def write() -> None:
        pod.redis.now += timedelta(seconds=1)
        pod.redis.write()
        pod.uploads.work()

    def end() -> None:
        write()
        pod.redis.answers = False

    pod.redis.script = [write, write, write, write, write, write, end]
    Worker(pod.archiver).run(told_to_stop())
    assert pod.store.restored(None) == 7


def test_when_it_is_told_to_stop_it_does_not_wait_for_a_second_site_that_is_away(pod: Pod) -> None:
    pod.store.is_away = True
    pod.redis.write()
    Worker(pod.archiver).run(told_to_stop())


def test_the_report_says_what_can_be_restored(pod: Pod) -> None:
    program, stopping = Worker(pod.archiver), Event()

    def go_on() -> None:
        pod.redis.now += timedelta(seconds=5)
        pod.redis.write()
        pod.uploads.work()

    pod.redis.script = [go_on, go_on, go_on, pod.redis.become_replica, stopping.set]
    program.run(stopping)
    session = {"name": "20261201T120005000000Z-carts-1", "from": "2026-12-01T12:00:00+00:00"}
    assert report(program) == {
        "sessions": [session | {"until": "2026-12-01T12:00:07+00:00"}],
        "comparable": "",
        "message": "",
    }


def test_the_report_says_which_base_can_be_compared_with_the_one_before_it(pod: Pod) -> None:
    pod.round()
    pod.redis.rewrite()
    for _ in range(3):
        pod.round()
    assert report(Worker(pod.archiver))["comparable"] == pod.archiver.delivered[1].session


def test_the_report_says_what_is_wrong(pod: Pod) -> None:
    program = Worker(pod.archiver)
    pod.store.is_away = True
    pod.redis.write()
    program.run(told_to_stop())
    assert "nobody there" in str(report(program)["message"])


def test_after_a_mistake_of_its_own_it_begins_anew(pod: Pod, caplog: pytest.LogCaptureFixture) -> None:
    program, stopping = Worker(pod.archiver), Event()

    def fail() -> None:
        pod.redis.now += timedelta(seconds=5)
        raise ValueError("no snapshot")

    def go_on() -> None:
        assert report(program)["message"] == "ValueError: no snapshot"
        pod.redis.become_replica()
        stopping.set()

    pod.redis.script = [lambda: None, fail, go_on]
    program.run(stopping)
    assert report(program)["message"] == ""
    assert "a round has failed" in caplog.text


def ask(port: int) -> tuple[int, bytes]:
    try:
        # On this computer, whatever proxy the shell has for the rest of the world.
        with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{port}/", timeout=5) as response:
            return response.status, response.read()
    except HTTPError as error:
        with error:
            return error.code, error.read()


def test_whoever_asks_gets_the_report(pod: Pod, monkeypatch: pytest.MonkeyPatch) -> None:
    program = Worker(pod.archiver)
    server = worker.answer(program.report, port=0)
    try:
        assert ask(server.server_port) == (200, b'{"sessions": [], "comparable": "", "message": ""}')
        monkeypatch.setattr(worker, "_STUCK_SECONDS", -1)
        assert ask(server.server_port) == (503, b"")
    finally:
        server.shutdown()
        server.server_close()
