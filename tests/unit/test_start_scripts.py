"""How Redis starts: src/dbaas/pod/redis.sh."""

import gzip
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from unit.archiver.fakes import ARCHIVE, NOON, FakeStore, snapshot
from unit.server_on_fakes import (
    FIRST,
    IN_SYNC,
    LOST_ITS_PRIMARY,
    PRIMARY,
    RESTARTED_WITHOUT_PRIMARY,
    SECOND,
    THIRD,
    UNFINISHED,
    Server,
    all_name,
)

from dbaas_archiver.aof import find
from dbaas_archiver.layout import Folder
from dbaas_archiver.restore import fetch


def test_a_new_database_starts_with_its_first_server_as_the_primary(server: Server) -> None:
    server.sentinels, server.initialised, server.has_data = all_name(FIRST), False, False
    config = server.run("redis.sh")
    assert "== started with\nappendonly yes\n" in config
    assert "replicaof" not in config
    assert f"replica-announce-ip {FIRST}\n" in config


def test_every_other_server_starts_as_a_replica_that_sentinel_may_not_choose_yet(server: Server) -> None:
    server.name, server.sentinels = "carts-1", all_name(FIRST)
    config = server.run("redis.sh")
    assert f"replicaof {FIRST} 6379\nreplica-priority 0\n" in config
    assert f"replica-announce-ip {SECOND}\n" in config


@pytest.mark.parametrize("sentinels", [{}, {FIRST: FIRST}, {FIRST: FIRST, SECOND: SECOND}, {FIRST: "ERR unknown"}])
def test_without_a_majority_of_sentinels_nobody_starts(server: Server, sentinels: dict[str, str]) -> None:
    server.sentinels = sentinels
    assert server.run("redis.sh") == "waiting: fewer than 2 sentinels agree on a primary\n"
    assert server.code == 0


def test_two_sentinels_are_enough(server: Server) -> None:
    server.sentinels = {SECOND: SECOND, THIRD: SECOND}
    assert f"replicaof {SECOND} 6379" in server.run("redis.sh")


def test_an_empty_disk_never_becomes_the_primary_of_a_database_that_was_in_use(server: Server) -> None:
    server.sentinels, server.has_data = all_name(FIRST), False
    assert server.run("redis.sh") == "waiting: not the primary, because this disk is empty and the database is not\n"


def restore_until(moment: datetime | None) -> Callable[[Path], None]:
    """What the program that runs before Redis puts on the disk."""
    store, folder = FakeStore(), Folder(ARCHIVE, "a-session")
    log = f"#TS:{NOON.timestamp():.0f}\n4\n".encode()
    store.contents[folder.base(NOON)] = snapshot(NOON, 3)
    store.contents[folder.piece(0, len(log), NOON + timedelta(seconds=9))] = gzip.compress(log)
    return partial(fetch, store, ARCHIVE, moment)


@pytest.mark.parametrize(
    ("moment", "checks"),
    [
        (None, ["--fix MANIFEST (y)"]),
        # The end of a log may be a part of a write. With that, the other check would refuse the log.
        (NOON + timedelta(seconds=5), ["--fix MANIFEST (y)", "--truncate-to-timestamp 1796126405 MANIFEST ()"]),
    ],
)
def test_a_restored_log_ends_at_the_wanted_second(server: Server, moment: datetime | None, checks: list[str]) -> None:
    server.sentinels, server.initialised, server.has_data = all_name(FIRST), False, False
    server.prepare = restore_until(moment)
    config = server.run("redis.sh")
    assert [each.replace("/data/restored/appendonly.aof.manifest", "MANIFEST") for each in server.checks] == checks
    assert "== started with" in config
    assert "replicaof" not in config
    (place,) = (server.root / "data").iterdir()
    assert place.name == "appendonlydir"
    assert find(place).log == {1: "appendonly.aof.1.incr.aof"}
    assert len(list(place.iterdir())) == 3


@pytest.mark.parametrize("other", [PRIMARY, IN_SYNC, LOST_ITS_PRIMARY])
def test_a_primary_that_crashed_gives_way_to_a_server_that_may_know_more(server: Server, other: str) -> None:
    server.sentinels, server.redis = all_name(FIRST), {THIRD: other}
    expected = "waiting: not the primary, because another server may have writes that this disk misses\n"
    assert server.run("redis.sh") == expected


@pytest.mark.parametrize("others", [{}, {SECOND: RESTARTED_WITHOUT_PRIMARY, THIRD: RESTARTED_WITHOUT_PRIMARY}])
def test_after_a_power_cut_the_old_primary_goes_on_with_its_data(server: Server, others: dict[str, str]) -> None:
    server.sentinels, server.redis = all_name(FIRST), others
    config = server.run("redis.sh")
    assert "== started with" in config
    assert "replicaof" not in config


def test_a_single_server_asks_nobody(server: Server) -> None:
    server.addresses = (FIRST,)
    assert "== started with" in server.run("redis.sh")


def test_a_single_server_does_not_start_empty_after_it_was_in_use(server: Server) -> None:
    server.addresses, server.has_data = (FIRST,), False
    assert "this disk is empty and the database is not" in server.run("redis.sh")


def test_customers_may_do_everything_but_run_the_server(server: Server) -> None:
    server.sentinels = all_name(FIRST)
    config = server.run("redis.sh")
    assert (
        "user customer on >of-the-customer ~* &[^_]* +@all -@admin -migrate (&* +subscribe +psubscribe +ssubscribe)\n"
    ) in config
    assert "user platform on >of-the-platform ~* &* +@all\n" in config
    assert "masteruser platform\nmasterauth of-the-platform\n" in config


def test_a_server_that_was_stopped_while_it_copied_from_the_others_does_not_teach_them(server: Server) -> None:
    """It was the primary all the same, and all three have lost their power. Its disk has an older state than theirs."""
    server.sentinels = all_name(FIRST)
    server.redis = {SECOND: RESTARTED_WITHOUT_PRIMARY, THIRD: RESTARTED_WITHOUT_PRIMARY}
    server.prepare = lambda data: (data / UNFINISHED).touch()
    expected = "waiting: not the primary, because it was stopped before it had everything of the others on its disk\n"
    assert server.run("redis.sh") == expected
