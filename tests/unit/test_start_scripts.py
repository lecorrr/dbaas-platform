"""The scripts that start Redis and Sentinel, run by a real shell. The programs that they call are stand-ins."""

import gzip
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from importlib.resources import files
from pathlib import Path

import pytest
from unit.archiver.fakes import ARCHIVE, NOON, FakeStore, snapshot

from dbaas_archiver.aof import find
from dbaas_archiver.layout import Folder
from dbaas_archiver.restore import fetch

ADDRESSES = ("10.0.0.1", "10.0.0.2", "10.0.0.3")
FIRST, SECOND, THIRD = ADDRESSES

PRIMARY = "role:master\r\n"


def replica(link: str = "up", down_since: int | None = None, priority: int = 100, **persistence: int) -> str:
    """What it says about itself, as far as somebody looks at it."""
    fields: dict[str, object] = {"role": "slave", "master_link_status": link, "master_sync_in_progress": 0}
    if down_since is not None:
        fields["master_link_down_since_seconds"] = down_since
    fields |= {"slave_priority": priority, "aof_enabled": 1, "aof_rewrite_in_progress": 0, "aof_rewrite_scheduled": 0}
    return "".join(f"{name}:{value}\r\n" for name, value in (fields | persistence).items())


IN_SYNC = replica()
LOST_ITS_PRIMARY = replica("down", 4)
RESTARTED_WITHOUT_PRIMARY = replica("down", -1, priority=0)
# Its log is written here, until the first snapshot after a full copy is complete.
UNFINISHED = "appendonlydir/temp-appendonly.aof.incr"

# Answers from a folder. An address without a file there is a dead server. Some answers are for one look only: before
# the first sleep, after it, and so on. What somebody sets is written down.
REDIS_CLI = """#!/bin/sh
while [ "$1" != -h ]; do shift; done
case "$5 $6" in *" set") echo "$7 $8 $9" >>"$ANSWERS/settings"; echo OK; exit ;; esac
for file in "$ANSWERS/$2-$4-$5.$(cat "$ANSWERS/slept")" "$ANSWERS/$2-$4-$5"; do
  [ -e "$file" ] && exec cat "$file"
done
"""
# A script that waits would wait for ever. The sleep after the last look ends it, the way Kubernetes would.
SLEEP = """#!/bin/sh
slept=$(($(cat "$ANSWERS/slept") + 1))
echo "$slept" >"$ANSWERS/slept"
[ "$slept" -lt "$LOOKS" ] || kill -TERM $PPID
"""
CHECK_AOF = """#!/bin/sh
read -r answer
echo "$* ($answer)" >>"$ANSWERS/checks"
"""
SHOW_CONFIG = """#!/bin/sh
echo "== started with"
cat "$1"
"""


@dataclass
class Server:
    """One server of a Redis database, on a disk of its own."""

    root: Path
    name: str = "carts-0"
    addresses: tuple[str, ...] = ADDRESSES
    sentinels: dict[str, str] = field(default_factory=dict)
    redis: dict[str, str] = field(default_factory=dict)
    # What this Redis says about itself and its clients, each time that somebody looks.
    looks: list[tuple[str, str]] = field(default_factory=list)
    initialised: bool = True
    has_data: bool = True
    # Puts something on the disk before the start.
    prepare: Callable[[Path], None] = lambda _: None
    # What Sentinel wrote down before it was stopped.
    remembered: str = ""

    def run(self, script: str) -> str:
        for folder in ("platform", "secrets", "data", "run/redis", "bin", "answers"):
            (self.root / folder).mkdir(parents=True)
        for each in files("dbaas").joinpath("pod").iterdir():
            (self.root / "platform" / each.name).write_text(self._moved(each.read_text()))
        (self.root / "platform" / "redis.conf").write_text("appendonly yes\n")
        (self.root / "secrets" / "platform").write_text("of-the-platform")
        (self.root / "secrets" / "customer").write_text("of-the-customer")
        if self.initialised:
            (self.root / "platform" / "initialised").touch()
        if self.has_data:
            (self.root / "data" / "appendonlydir").mkdir()
        self.prepare(self.root / "data")
        if self.remembered:
            (self.root / "data" / "sentinel.conf").write_text(self.remembered)
        for address, primary in self.sentinels.items():
            (self.root / "answers" / f"{address}-26379-sentinel").write_text(f"{primary}\r\n6379\r\n")
        for address, info in self.redis.items():
            (self.root / "answers" / f"{address}-6379-info").write_text(info)
            (self.root / "answers" / f"{address}-6379-ping").write_text("PONG\r\n")
        for number, (info, clients) in enumerate(self.looks):
            (self.root / "answers" / f"127.0.0.1-6379-info.{number}").write_text(info)
            (self.root / "answers" / f"127.0.0.1-6379-client.{number}").write_text(clients)
        (self.root / "answers" / "127.0.0.1-6379-shutdown").write_text("(Redis stops)\r\n")
        (self.root / "answers" / "slept").write_text("0")
        programs = {
            "redis-check-aof": CHECK_AOF,
            "redis-cli": REDIS_CLI,
            "redis-sentinel": SHOW_CONFIG,
            "redis-server": SHOW_CONFIG,
            "sleep": SLEEP,
        }
        for name, text in programs.items():
            program = self.root / "bin" / name
            program.write_text(text)
            program.chmod(0o755)
        environment = {
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "ANSWERS": str(self.root / "answers"),
            "LOOKS": str(len(self.looks)),
            "SERVER": self.name,
            "SERVERS": " ".join(self.addresses),
        }
        command = ["/bin/sh", str(self.root / "platform" / script)]
        result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=20, check=False)
        self.code = result.returncode
        self.settings, self.checks = self._written("settings"), self._written("checks")
        return result.stdout

    def _written(self, name: str) -> list[str]:
        file = self.root / "answers" / name
        return file.read_text().replace(str(self.root), "").splitlines() if file.exists() else []

    def _moved(self, script: str) -> str:
        for folder in ("/platform/", "/secrets/", "/data/", "/run/redis/"):
            script = script.replace(folder, f"{self.root}{folder}")
        return script


@pytest.fixture
def server(tmp_path: Path) -> Server:
    return Server(tmp_path)


def all_name(primary: str) -> dict[str, str]:
    return dict.fromkeys(ADDRESSES, primary)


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


def test_the_first_sentinels_watch_the_first_server(server: Server) -> None:
    server.name, server.initialised = "carts-2", False
    config = server.run("sentinel.sh")
    assert f"sentinel monitor carts {FIRST} 6379 2\n" in config
    assert f"sentinel announce-ip {THIRD}\n" in config


def test_a_sentinel_with_a_new_disk_learns_from_the_others(server: Server) -> None:
    server.sentinels = {THIRD: SECOND}
    assert f"sentinel monitor carts {SECOND} 6379 2\n" in server.run("sentinel.sh")


def test_a_sentinel_with_a_new_disk_does_not_guess(server: Server) -> None:
    assert server.run("sentinel.sh") == "waiting: no other sentinel says who the primary is\n"


def test_a_sentinel_keeps_its_id_after_it_has_lost_its_disk(tmp_path: Path) -> None:
    before, after = Server(tmp_path / "before", initialised=False), Server(tmp_path / "after", initialised=False)
    another = Server(tmp_path / "another", name="carts-1", initialised=False)
    ids = [
        [line for line in each.run("sentinel.sh").splitlines() if line.startswith("sentinel myid ")]
        for each in (before, after, another)
    ]
    assert ids[0] == ids[1] != ids[2]


def test_a_sentinel_goes_on_with_what_it_remembers(server: Server) -> None:
    server.remembered, server.sentinels = "sentinel monitor carts 10.0.0.9 6379 2\n", all_name(FIRST)
    assert server.run("sentinel.sh") == f"== started with\n{server.remembered}"


UP = "uptime_in_seconds:10\r\n"


def followed_by(*lags: int, state: str = "online") -> str:
    replicas = [
        f"slave{n}:ip=10.0.0.{n},port=6379,state={state},offset=9,lag={lag},io-thread=0\r\n"
        for n, lag in enumerate(lags)
    ]
    return UP + PRIMARY + "".join(replicas)


def client(name: str, idle: int, user: str = "platform") -> str:
    """A line of "client list", as Redis 8.12 writes it."""
    return (
        f"id=115 addr=10.42.2.147:41934 laddr=10.42.1.147:6379 fd=11 name={name} age=127 idle={idle} flags=N db=0 "
        f"sub=0 psub=0 multi=-1 qbuf=0 obl=0 tot-mem=2400 events=r cmd=ping user={user} redir=-1 resp=2 lib-name=\r\n"
    )


OWN, SECOND_ONE = client("sentinel-d03b267a-cmd", 0), client("sentinel-6e2273ee-cmd", 1)
SILENT = client("sentinel-6e2273ee-cmd", 2) + client("sentinel-a72dd031-cmd", 60)


@pytest.mark.parametrize(
    ("info", "clients", "stops"),
    [
        (followed_by(2, 4), OWN + SILENT, True),
        (followed_by(), OWN, True),
        # A replica that was being filled when the network broke.
        (followed_by(0, state="send_bulk"), OWN + SILENT, True),
        (followed_by(), OWN + client("sentinel-6e2273ee-cmd", 0, user="customer") + client("cart-service", 0), True),
        (followed_by(3, 1), OWN + SILENT, False),
        # The two others were away. One has come back, and both sentinels have made this server the primary.
        (followed_by(), OWN + SECOND_ONE, False),
        (PRIMARY + UP.replace("10", "9"), "", False),
        (UP + IN_SYNC, OWN + SILENT, False),
        (UP + LOST_ITS_PRIMARY, OWN + SILENT, False),
    ],
    ids=[
        "cut off",
        "the others have never come",
        "with half a replica",
        "a customer with the name of a sentinel",
        "one replica follows",
        "a new primary",
        "just started",
        "a replica",
        "a replica that is cut off",
    ],
)
def test_a_primary_that_is_cut_off_stops(server: Server, info: str, clients: str, *, stops: bool) -> None:
    server.looks = [(info, clients)] * 2
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    assert ("(Redis stops)" in server.run("sentinel.sh")) is stops


CUT_OFF = (followed_by(), OWN + SILENT)


def test_a_primary_that_is_cut_off_is_told_to_stop_until_it_does(server: Server) -> None:
    """Redis refuses for as long as its first snapshot after a full copy is not complete."""
    server.looks = [CUT_OFF] * 4
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    said = server.run("sentinel.sh")
    assert said.count("(Redis stops)") == 3
    assert said.count("stopping Redis: ") == 1


@pytest.mark.parametrize(
    "then",
    [(followed_by(), OWN + SECOND_ONE), (followed_by(0), OWN + SILENT), (UP + IN_SYNC, OWN)],
    ids=["the other sentinels are back", "a replica is back", "it has become a replica"],
)
def test_one_look_is_not_enough_to_stop_a_primary(server: Server, then: tuple[str, str]) -> None:
    """The sentinel that makes a server the primary ends all connections to it except its own."""
    server.looks = [CUT_OFF, then, CUT_OFF, then]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    assert "(Redis stops)" not in server.run("sentinel.sh")


EVERY_30_SECONDS, EVERY_10_SECONDS = "carts failover-timeout 15000", "carts failover-timeout 5000"


@pytest.mark.parametrize(
    ("looks", "settings"),
    [
        (
            [IN_SYNC, LOST_ITS_PRIMARY, LOST_ITS_PRIMARY, IN_SYNC],
            [EVERY_30_SECONDS, EVERY_10_SECONDS, EVERY_30_SECONDS],
        ),
        ([IN_SYNC, LOST_ITS_PRIMARY, PRIMARY], [EVERY_30_SECONDS, EVERY_10_SECONDS, EVERY_30_SECONDS]),
        ([LOST_ITS_PRIMARY, LOST_ITS_PRIMARY], [EVERY_30_SECONDS]),
        (["", RESTARTED_WITHOUT_PRIMARY], [EVERY_30_SECONDS]),
    ],
    ids=["it was there", "its replica takes over", "it has started since", "all have started since"],
)
def test_a_sentinel_that_saw_the_primary_go_asks_for_votes_more_often(
    server: Server, looks: list[str], settings: list[str]
) -> None:
    """The others refuse every replica. Whenever one of them is elected, nothing happens until the next election."""
    server.looks = [(each, "") for each in looks]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    server.run("sentinel.sh")
    assert [each for each in server.settings if "failover-timeout" in each] == settings


MAY_NOT, MAY = "replica-priority 0 ", "replica-priority 100 "
CHOSEN, PREFERRED = replica("down", -1, priority=1), replica(priority=1)


@pytest.mark.parametrize(
    ("looks", "settings"),
    [
        (
            [
                replica("down", -1, 0),
                replica("down", -1, 0, master_sync_in_progress=1),
                replica(priority=0, aof_rewrite_in_progress=1),
                replica(priority=0),
                replica(),
            ],
            [MAY],
        ),
        ([replica(priority=0, aof_rewrite_scheduled=1), replica("down", 1, 0, aof_rewrite_scheduled=1)], []),
        ([replica("down", 1, 0, aof_rewrite_in_progress=1), replica("down", 3, 0)], [MAY]),
        ([PRIMARY, PRIMARY, replica("down", -1), replica(priority=0)], [MAY, MAY_NOT, MAY]),
        ([PRIMARY, replica(aof_rewrite_scheduled=1), replica(priority=0)], [MAY, MAY_NOT, MAY]),
        ([replica("down", 2, master_sync_in_progress=1)], [MAY_NOT]),
        ([replica("down", 2, aof_enabled=0)], [MAY_NOT]),
        ([IN_SYNC, replica(aof_rewrite_in_progress=1), LOST_ITS_PRIMARY], []),
        ([replica("down", -1, 0), CHOSEN, CHOSEN, PRIMARY, PRIMARY], [MAY]),
        ([CHOSEN] * 61 + [replica("down", -1, 0)], [MAY_NOT]),
        ([PREFERRED] * 5, []),
        ([PREFERRED] * 61 + [IN_SYNC], [MAY]),
        ([replica(priority=1, aof_rewrite_scheduled=1)], [MAY_NOT]),
        (["", ""], []),
    ],
    ids=[
        "a replica starts",
        "there is no room for its snapshot",
        "the primary dies before its snapshot is complete",
        "a primary becomes a replica",
        "a primary has become a replica, and was too fast for us",
        "it copies everything once more",
        "it is reading the copy",
        "an ordinary rewrite changes nothing",
        "somebody has chosen it, and it takes over",
        "somebody has chosen it, and it does not take over",
        "the lab moves the primary there",
        "the lab was killed before it could tidy up",
        "it was chosen too early",
        "Redis does not answer",
    ],
)
def test_sentinel_may_choose_a_replica_that_has_everything_on_its_disk(
    server: Server, looks: list[str], settings: list[str]
) -> None:
    server.looks = [(each, "") for each in looks]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    server.run("sentinel.sh")
    assert [each for each in server.settings if each.startswith("replica-priority")] == settings


def test_sentinel_does_not_choose_a_replica_whose_first_snapshot_is_not_complete(server: Server) -> None:
    """INFO looks as in an ordinary rewrite. Only the name of a file tells them apart."""
    server.looks = [(replica(aof_rewrite_in_progress=1), "")]
    server.remembered = "sentinel monitor carts 10.0.0.1 6379 2\n"
    server.prepare = lambda data: (data / UNFINISHED).touch()
    server.run("sentinel.sh")
    assert MAY_NOT in server.settings


def test_a_server_that_was_stopped_while_it_copied_from_the_others_does_not_teach_them(server: Server) -> None:
    """It was the primary all the same, and all three have lost their power. Its disk has an older state than theirs."""
    server.sentinels = all_name(FIRST)
    server.redis = {SECOND: RESTARTED_WITHOUT_PRIMARY, THIRD: RESTARTED_WITHOUT_PRIMARY}
    server.prepare = lambda data: (data / UNFINISHED).touch()
    expected = "waiting: not the primary, because it was stopped before it had everything of the others on its disk\n"
    assert server.run("redis.sh") == expected


@pytest.mark.parametrize(
    ("info", "ready"),
    [
        (PRIMARY, True),
        (IN_SYNC, True),
        (replica(priority=0), False),
        (LOST_ITS_PRIMARY, True),
        (LOST_ITS_PRIMARY.replace(":4", ":61"), False),
        (RESTARTED_WITHOUT_PRIMARY, False),
    ],
)
def test_customers_read_only_from_a_server_that_is_up_to_date(server: Server, info: str, *, ready: bool) -> None:
    server.redis = {"127.0.0.1": info}
    server.run("ready.sh")
    assert (server.code == 0) is ready


@pytest.mark.parametrize(("named", "ready"), [(FIRST, True), (THIRD, False), (None, True)])
def test_customers_do_not_read_from_a_primary_that_is_none_any_more(
    server: Server, named: str | None, *, ready: bool
) -> None:
    """It was asleep, or cut off. The sentinel beside it knows better, if it is there."""
    server.redis, server.sentinels = {"127.0.0.1": PRIMARY}, {"127.0.0.1": named} if named else {}
    server.run("ready.sh")
    assert (server.code == 0) is ready


def test_a_server_that_is_still_loading_is_not_ready(server: Server) -> None:
    server.run("ready.sh")
    assert server.code != 0
