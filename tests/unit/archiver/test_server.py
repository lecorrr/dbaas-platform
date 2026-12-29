import socket
import time
from collections.abc import Iterator
from dataclasses import replace
from threading import Thread

import pytest
from redis._parsers.helpers import parse_info

from dbaas_archiver.server import Server, State, state_in

# Of a Redis 8.12.2 with two replicas, as far as anybody reads it here.
INFO = """\
# Server
redis_version:8.12.2
run_id:7b6cec13b619f4dc9214f10b8286ed38fc148ad0
# Persistence
loading:0
aof_enabled:1
aof_rewrite_in_progress:0
aof_rewrite_scheduled:0
aof_last_write_status:ok
# Replication
role:master
master_replid2:0000000000000000000000000000000000000000
connected_slaves:2
slave0:ip=10.43.106.60,port=6379,state=online,offset=3557652,lag=4,io-thread=0
slave1:ip=10.43.216.178,port=6379,state=online,offset=3557652,lag=1,io-thread=0
"""
STATE = State("7b6cec13b619f4dc9214f10b8286ed38fc148ad0/0", True, 1, has_files=True, can_write=True)


def state(*changes: tuple[str, str]) -> State | None:
    info = INFO
    for old, new in changes:
        assert old in info
        info = info.replace(old, new)
    return state_in(parse_info(info))  # type: ignore[no-untyped-call]  # of redis-py, which reads the answer with it


def test_a_primary_says_how_its_best_replica_is() -> None:
    assert state() == STATE


def test_a_replica_that_is_still_copying_does_not_count() -> None:
    copying = ("state=online,offset=3557652,lag=1", "state=send_bulk,offset=0,lag=0")
    assert state(copying) == replace(STATE, lag_seconds=4)


def test_a_primary_may_have_no_replica() -> None:
    assert state(("connected_slaves:2", "connected_slaves:0")) == replace(STATE, lag_seconds=None)


def test_a_replica_says_that_it_is_one() -> None:
    replica = [("role:master", "role:slave"), ("connected_slaves:2", "connected_slaves:0")]
    assert state(*replica) == replace(STATE, is_primary=False, lag_seconds=None)


def test_a_primary_that_was_a_replica_in_between_is_not_the_same_any_more() -> None:
    """This can pass unseen while the second site does not answer. Its second ID is that of the last one it followed."""
    followed = "3dffece0397b451ea6823acef10f413818fb6afd"
    now = state(("replid2:0000000000000000000000000000000000000000", f"replid2:{followed}"))
    assert now == replace(STATE, run=f"7b6cec13b619f4dc9214f10b8286ed38fc148ad0/{followed}")


def test_a_redis_that_is_still_reading_its_files_has_no_answer_yet() -> None:
    assert state(("loading:0", "loading:1")) is None


@pytest.mark.parametrize("name", ["aof_rewrite_in_progress", "aof_rewrite_scheduled"])
def test_during_a_rewrite_nobody_knows_whether_the_files_have_everything(name: str) -> None:
    """After a full copy they do not until the first one has ended, and INFO does not tell that from any other."""
    assert state((f"{name}:0", f"{name}:1")) == replace(STATE, has_files=False)
    assert state(("aof_enabled:1", "aof_enabled:0")) == replace(STATE, has_files=False)


def test_it_says_when_it_cannot_write_its_log() -> None:
    assert state(("aof_last_write_status:ok", "aof_last_write_status:err")) == replace(STATE, can_write=False)


@pytest.fixture
def deaf_port() -> Iterator[int]:
    """Whoever connects there is hung up on."""
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def hang_up() -> None:
            while True:
                try:
                    listener.accept()[0].close()
                except OSError:
                    return

        Thread(target=hang_up, daemon=True).start()
        yield listener.getsockname()[1]
        listener.shutdown(socket.SHUT_RDWR)


def test_a_redis_that_does_not_answer_is_no_error_and_takes_no_time(deaf_port: int) -> None:
    server, begin = Server("secret", deaf_port), time.monotonic()
    assert server.look() is None
    server.rewrite_log()
    assert time.monotonic() - begin < 0.5
